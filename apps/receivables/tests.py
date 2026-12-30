from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import uuid

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.billing.models import SubscriptionModuleBalance
from apps.companies.models import Company
from apps.contacts.models import CommercialContact
from apps.inventory.models import StorageLocation, Warehouse
from apps.invoicing.models import ElectronicNote, SalesInvoice, SalesInvoicePayment
from apps.plans.models import Plan
from apps.pos.models import PosEstablishment, PosRegister, PosReturn, PosSale, PosShift
from apps.receivables.models import (
    CustomerPayment,
    PaymentApplication,
    ReceivableAccount,
    ReceivableAdjustment,
    ReceivableReversal,
    ReceivableSyncIssue,
)
from apps.receivables.receipts import render_collection_receipt_html
from apps.receivables.services import (
    ReceivableError,
    SYNC_ALREADY_APPLIED,
    SYNC_APPLIED,
    SYNC_NOT_APPLICABLE,
    SYNC_PENDING_DEPENDENCY,
    apply_electronic_note_to_receivable,
    apply_pos_return_to_receivable,
    ensure_receivable_for_invoice,
    get_payment_means_options,
    record_receivable_sync_issue,
    register_payment,
    retry_pending_sync_issues,
    reverse_payment,
    sync_electronic_note_to_receivable,
    sync_pos_return_to_receivable,
    sync_receivable_for_invoice,
)
from apps.subscriptions.models import Subscription
from apps.tenants.models import Tenant, TenantUser


class ReceivablesModuleTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email="cartera-owner@nuvvi.local", password="StrongPassword123!", full_name="Owner QA")
        self.readonly = User.objects.create_user(email="cartera-ro@nuvvi.local", password="StrongPassword123!", full_name="Readonly QA")
        self.other_owner = User.objects.create_user(email="cartera-other@nuvvi.local", password="StrongPassword123!", full_name="Other QA")

        self.tenant = Tenant.objects.create(name="Tenant Cartera", status=Tenant.Status.ACTIVE)
        self.other_tenant = Tenant.objects.create(name="Other Tenant Cartera", status=Tenant.Status.ACTIVE)
        TenantUser.objects.create(tenant=self.tenant, user=self.owner, role=TenantUser.Role.OWNER, is_active=True)
        TenantUser.objects.create(tenant=self.tenant, user=self.readonly, role=TenantUser.Role.READONLY, is_active=True)
        TenantUser.objects.create(tenant=self.other_tenant, user=self.other_owner, role=TenantUser.Role.OWNER, is_active=True)

        self.company = Company.objects.create(
            tenant=self.tenant,
            owner_user=self.owner,
            environment="sandbox",
            legal_name="EMPRESA CARTERA SAS",
            nit="900777888",
            email="cartera@nuvvi.local",
        )
        self.other_company = Company.objects.create(
            tenant=self.other_tenant,
            owner_user=self.other_owner,
            environment="sandbox",
            legal_name="OTRA CARTERA SAS",
            nit="900888999",
            email="otra-cartera@nuvvi.local",
        )
        self.wh = Warehouse.objects.create(company=self.company, name="Principal", code="WHC")
        self.loc = StorageLocation.objects.create(company=self.company, warehouse=self.wh, name="Sede Principal", code="LOCC")
        self.customer = CommercialContact.objects.create(
            tenant=self.tenant,
            contact_type=CommercialContact.TYPE_CUSTOMER,
            identity_document_id="1",
            company_name="Cliente Crédito QA",
            dni="1020304050",
            email="cliente@qa.local",
        )
        plan = Plan.objects.create(code="CARTERA-QA", name="Plan QA")
        now = timezone.now()
        sub = Subscription.objects.create(
            tenant=self.tenant,
            plan=plan,
            status=Subscription.Status.ACTIVE,
            current_period_start=now - timedelta(days=1),
            current_period_end=now + timedelta(days=30),
        )
        self.balance = SubscriptionModuleBalance.objects.create(
            subscription=sub,
            tenant=self.tenant,
            company=self.company,
            company_nit_snapshot=self.company.nit,
            module=SubscriptionModuleBalance.Module.INVOICING,
            quota=50,
            consumed_documents=1,
            committed_documents=0,
            period_starts_at=now - timedelta(days=1),
            period_ends_at=now + timedelta(days=30),
            status=SubscriptionModuleBalance.Status.ACTIVE,
        )

        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    def _make_credit_invoice(self, *, total="100000.00", due_days=30, due_date=None, payment_terms=SalesInvoice.PAYMENT_CREDIT, fiscal_number="FEV100"):
        inv = SalesInvoice.objects.create(
            company=self.company,
            customer=self.customer,
            customer_name=self.customer.company_name,
            customer_dni=self.customer.dni,
            location=self.loc,
            environment="sandbox",
            status=SalesInvoice.STATUS_VALIDATED,
            payment_terms=payment_terms,
            credit_days=due_days,
            credit_due_date=due_date or (timezone.localdate() + timedelta(days=due_days)),
            fiscal_number=fiscal_number,
            cufe=f"cufe-{uuid.uuid4().hex}",
            subtotal_gross=Decimal(total),
            subtotal_net=Decimal(total),
            total=Decimal(total),
            issued_at=timezone.now(),
            validated_at=timezone.now(),
            created_by=self.owner,
        )
        SalesInvoicePayment.objects.create(
            invoice=inv,
            payment_method_id=SalesInvoicePayment.METHOD_CREDIT if payment_terms == SalesInvoice.PAYMENT_CREDIT else SalesInvoicePayment.METHOD_CASH,
            means_payment_id=10,
            means_payment_name="Efectivo",
            value_paid=Decimal(total),
            due_date=inv.credit_due_date,
        )
        return inv

    def test_full_credit_lifecycle_payments_reversal_guards_and_fiscal_immutability(self):
        # 1) Factura de contado NO crea cuenta por cobrar
        cash_inv = self._make_credit_invoice(payment_terms=SalesInvoice.PAYMENT_CASH, fiscal_number="FEV-CASH")
        self.assertIsNone(ensure_receivable_for_invoice(cash_inv))

        # 2) Factura a crédito por $100.000 -> idempotente
        inv = self._make_credit_invoice(total="100000.00", fiscal_number="FEV-CR-1")
        acc1 = ensure_receivable_for_invoice(inv, actor=self.owner)
        acc2 = ensure_receivable_for_invoice(inv, actor=self.owner)
        self.assertEqual(acc1.id, acc2.id)
        self.assertEqual(acc1.balance_due, Decimal("100000.00"))
        self.assertEqual(acc1.status, ReceivableAccount.STATUS_PENDING)

        # 3) Abono $30.000 -> saldo $70.000
        res1 = self.client.post(
            f"/api/receivables/accounts/{acc1.id}/payments/?company_id={self.company.id}",
            {
                "amount": "30000.00",
                "payment_date": timezone.localdate().isoformat(),
                "means_payment_id": 10,
                "reference": "REC-EF-1",
                "idempotency_key": "idem-30k",
            },
            format="json",
        )
        self.assertEqual(res1.status_code, 201, res1.data)
        self.assertEqual(res1.data["account"]["balance_due"], "70000.00")
        self.assertEqual(res1.data["account"]["status"], "partial")
        self.assertEqual(res1.data["payment"]["means_payment_name"], "Efectivo")

        # 4) Reintento idempotente con misma clave y EXACTAMENTE los mismos datos -> 200 sin duplicar
        res1_dup = self.client.post(
            f"/api/receivables/accounts/{acc1.id}/payments/?company_id={self.company.id}",
            {
                "amount": "30000.00",
                "payment_date": timezone.localdate().isoformat(),
                "means_payment_id": 10,
                "reference": "REC-EF-1",
                "idempotency_key": "idem-30k",
            },
            format="json",
        )
        self.assertEqual(res1_dup.status_code, 200)
        self.assertFalse(res1_dup.data["created"])
        self.assertEqual(CustomerPayment.objects.filter(company=self.company).count(), 1)

        # 5) Misma clave con monto distinto -> 409 conflicto
        res1_conflict = self.client.post(
            f"/api/receivables/accounts/{acc1.id}/payments/?company_id={self.company.id}",
            {
                "amount": "15000.00",
                "payment_date": timezone.localdate().isoformat(),
                "means_payment_id": 10,
                "idempotency_key": "idem-30k",
            },
            format="json",
        )
        self.assertEqual(res1_conflict.status_code, 409)

        # 6) Abono $50.000 -> saldo $20.000
        res2 = self.client.post(
            f"/api/receivables/accounts/{acc1.id}/payments/?company_id={self.company.id}",
            {"amount": "50000.00", "payment_date": timezone.localdate().isoformat(), "means_payment_id": 47, "idempotency_key": "idem-50k"},
            format="json",
        )
        self.assertEqual(res2.status_code, 201)
        self.assertEqual(res2.data["account"]["balance_due"], "20000.00")
        self.assertEqual(res2.data["payment"]["means_payment_name"], "Transferencia débito bancaria")

        # 7) Validaciones: cero, negativo y sobrepago bloqueados
        for idx, bad_amount in enumerate(("0", "-1000", "25000")):
            r_bad = self.client.post(
                f"/api/receivables/accounts/{acc1.id}/payments/?company_id={self.company.id}",
                {
                    "amount": bad_amount,
                    "payment_date": timezone.localdate().isoformat(),
                    "means_payment_id": 10,
                    "idempotency_key": f"bad-amount-{idx}",
                },
                format="json",
            )
            self.assertEqual(r_bad.status_code, 400, f"Debió bloquear monto {bad_amount}")

        # 8) Pago final $20.000 -> Pagado ($0.00)
        res3 = self.client.post(
            f"/api/receivables/accounts/{acc1.id}/payments/?company_id={self.company.id}",
            {"amount": "20000.00", "payment_date": timezone.localdate().isoformat(), "means_payment_id": 49, "idempotency_key": "idem-20k"},
            format="json",
        )
        self.assertEqual(res3.status_code, 201)
        self.assertEqual(res3.data["account"]["balance_due"], "0.00")
        self.assertEqual(res3.data["account"]["status"], "paid")
        last_pay_id = res3.data["payment"]["id"]

        # 9) Pago adicional sobre factura ya pagada -> 409
        r_paid = self.client.post(
            f"/api/receivables/accounts/{acc1.id}/payments/?company_id={self.company.id}",
            {
                "amount": "1000.00",
                "payment_date": timezone.localdate().isoformat(),
                "means_payment_id": 10,
                "idempotency_key": "idem-after-paid",
            },
            format="json",
        )
        self.assertEqual(r_paid.status_code, 409)

        # 10) Reversar último abono ($20.000) -> saldo vuelve a $20.000 sin borrar historial
        rev_res = self.client.post(
            f"/api/receivables/payments/{last_pay_id}/reverse/?company_id={self.company.id}",
            {"reason": "Transferencia devuelta por el banco"},
            format="json",
        )
        self.assertEqual(rev_res.status_code, 200)
        self.assertEqual(rev_res.data["account"]["balance_due"], "20000.00")
        self.assertEqual(rev_res.data["account"]["status"], "partial")
        self.assertEqual(CustomerPayment.objects.filter(company=self.company).count(), 3)
        self.assertEqual(ReceivableReversal.objects.filter(company=self.company).count(), 1)

        # 11) Comprobante de recaudo claramente diferenciado de factura electrónica
        p3 = CustomerPayment.objects.get(id=last_pay_id)
        html_receipt = render_collection_receipt_html(p3)
        self.assertIn("No es factura electrónica", html_receipt)
        self.assertIn("PAGO REVERSADO", html_receipt)

        # 12) Snapshot fiscal intacto y los abonos NO consumen cupo documental
        inv.refresh_from_db()
        self.balance.refresh_from_db()
        self.assertEqual(inv.payments.count(), 1)
        self.assertEqual(inv.payments.first().value_paid, Decimal("100000.00"))
        self.assertEqual(self.balance.consumed_documents, 1)

        # 13) Medios de pago siempre legibles (sin etiquetas solo numéricas)
        for opt in get_payment_means_options():
            self.assertFalse(opt["label"].isdigit())

    def test_overdue_notes_pos_return_credit_balance_and_isolation(self):
        # Factura vencida hace 45 días -> bucket 31_60
        overdue_inv = self._make_credit_invoice(
            total="100000.00",
            due_date=timezone.localdate() - timedelta(days=45),
            fiscal_number="FEV-VENC-1",
        )
        acc = ensure_receivable_for_invoice(overdue_inv)
        self.assertEqual(acc.status, ReceivableAccount.STATUS_OVERDUE)

        # Nota débito por $20.000 -> saldo $120.000
        nd = ElectronicNote.objects.create(
            company=self.company, environment="sandbox", note_type=ElectronicNote.TYPE_DEBIT,
            source_invoice=overdue_inv, source_invoice_number="FEV-VENC-1", source_invoice_cufe=overdue_inv.cufe,
            source_invoice_date=date.today(), correction_code="1", correction_name="Intereses mora",
            customer=self.customer, customer_name=self.customer.company_name, customer_dni=self.customer.dni,
            total=Decimal("20000.00"), status=ElectronicNote.STATUS_VALIDATED, fiscal_number="ND1",
        )
        apply_electronic_note_to_receivable(nd)
        apply_electronic_note_to_receivable(nd)  # idempotente
        acc.refresh_from_db()
        self.assertEqual(acc.balance_due, Decimal("120000.00"))
        self.assertEqual(ReceivableAdjustment.objects.filter(account=acc).count(), 1)

        # Nota crédito por $150.000 -> saldo $0.00 y saldo a favor $30.000
        nc = ElectronicNote.objects.create(
            company=self.company, environment="sandbox", note_type=ElectronicNote.TYPE_CREDIT,
            source_invoice=overdue_inv, source_invoice_number="FEV-VENC-1", source_invoice_cufe=overdue_inv.cufe,
            source_invoice_date=date.today(), correction_code="1", correction_name="Devolución total",
            customer=self.customer, customer_name=self.customer.company_name, customer_dni=self.customer.dni,
            total=Decimal("150000.00"), status=ElectronicNote.STATUS_VALIDATED, fiscal_number="NC1",
        )
        apply_electronic_note_to_receivable(nc)
        acc.refresh_from_db()
        self.assertEqual(acc.balance_due, Decimal("0.00"))
        self.assertEqual(acc.credit_balance, Decimal("30000.00"))
        self.assertEqual(acc.status, ReceivableAccount.STATUS_PAID)

        # Devolución POS ligada a ElectronicNote NO debe duplicar ajuste
        est = PosEstablishment.objects.create(company=self.company, name="Sede 1", code="E1", warehouse=self.wh, default_location=self.loc)
        reg = PosRegister.objects.create(company=self.company, establishment=est, location=self.loc, name="Caja 1", terminal_number="001")
        shift = PosShift.objects.create(company=self.company, register=reg, cashier=self.owner)
        sale = PosSale.objects.create(
            company=self.company, environment="sandbox", establishment=est, register=reg, shift=shift,
            cashier=self.owner, sales_invoice=overdue_inv, total=Decimal("100000.00"), fiscal_status=PosSale.FISCAL_ACCEPTED,
        )
        ret_linked = PosReturn.objects.create(
            company=self.company, environment="sandbox", original_sale=sale, establishment=est, register=reg,
            shift=shift, cashier=self.owner, electronic_note=nc, fiscal_status=PosSale.FISCAL_ACCEPTED,
            total=Decimal("100000.00"), idempotency_key=uuid.uuid4(),
        )
        self.assertIsNone(apply_pos_return_to_receivable(ret_linked))

        # Devolución POS independiente SÍ aplica
        ret_ind = PosReturn.objects.create(
            company=self.company, environment="sandbox", original_sale=sale, establishment=est, register=reg,
            shift=shift, cashier=self.owner, electronic_note=None, fiscal_status=PosSale.FISCAL_ACCEPTED,
            total=Decimal("10000.00"), idempotency_key=uuid.uuid4(),
        )
        self.assertIsNotNone(apply_pos_return_to_receivable(ret_ind))
        acc.refresh_from_db()
        self.assertEqual(acc.credit_balance, Decimal("40000.00"))

        # Aislamiento entre dos empresas y permiso READONLY bloqueado
        other_client = APIClient()
        other_client.force_authenticate(self.other_owner)
        r_iso = other_client.get(f"/api/receivables/accounts/{acc.id}/?company_id={self.other_company.id}")
        self.assertEqual(r_iso.status_code, 404)

        ro_client = APIClient()
        ro_client.force_authenticate(self.readonly)
        r_ro = ro_client.post(
            f"/api/receivables/accounts/{acc.id}/payments/?company_id={self.company.id}",
            {
                "amount": "1000.00",
                "payment_date": timezone.localdate().isoformat(),
                "means_payment_id": 10,
                "idempotency_key": "idem-ro",
            },
            format="json",
        )
        self.assertEqual(r_ro.status_code, 403)

    def test_mixed_payment_invoice_registers_only_credit_balance_without_double_discount(self):
        # Factura $100.000: contado $30.000 + crédito $70.000 -> cartera $70.000
        inv = SalesInvoice.objects.create(
            company=self.company,
            customer=self.customer,
            customer_name=self.customer.company_name,
            customer_dni=self.customer.dni,
            location=self.loc,
            environment="sandbox",
            status=SalesInvoice.STATUS_VALIDATED,
            payment_terms=SalesInvoice.PAYMENT_CREDIT,
            credit_days=30,
            credit_due_date=timezone.localdate() + timedelta(days=30),
            fiscal_number="FEV-MIX-100",
            cufe=f"cufe-{uuid.uuid4().hex}",
            subtotal_gross=Decimal("100000.00"),
            subtotal_net=Decimal("100000.00"),
            total=Decimal("100000.00"),
            issued_at=timezone.now(),
            validated_at=timezone.now(),
            created_by=self.owner,
        )
        SalesInvoicePayment.objects.create(
            invoice=inv, payment_method_id=SalesInvoicePayment.METHOD_CASH,
            means_payment_id=10, means_payment_name="Efectivo", value_paid=Decimal("30000.00"),
        )
        SalesInvoicePayment.objects.create(
            invoice=inv, payment_method_id=SalesInvoicePayment.METHOD_CREDIT,
            means_payment_id=47, means_payment_name="Transferencia débito bancaria", value_paid=Decimal("70000.00"),
            due_date=timezone.localdate() + timedelta(days=15),
        )
        acc = ensure_receivable_for_invoice(inv, actor=self.owner)
        self.assertIsNotNone(acc)
        self.assertEqual(acc.original_invoice_total, Decimal("100000.00"))
        self.assertEqual(acc.initial_cash_paid, Decimal("30000.00"))
        self.assertEqual(acc.original_amount, Decimal("70000.00"))
        self.assertEqual(acc.balance_due, Decimal("70000.00"))
        self.assertEqual(acc.due_date, timezone.localdate() + timedelta(days=15))

        # Abonar $20.000 deja saldo $50.000 (NO descuenta $30.000 de contado otra vez)
        res = self.client.post(
            f"/api/receivables/accounts/{acc.id}/payments/?company_id={self.company.id}",
            {
                "amount": "20000.00",
                "payment_date": timezone.localdate().isoformat(),
                "means_payment_id": 10,
                "idempotency_key": "idem-mix-20k",
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.data["account"]["balance_due"], "50000.00")
        self.assertEqual(inv.payments.count(), 2)  # SalesInvoicePayment intacto

        # Nota crédito posterior de $60.000 sobre saldo restante $50.000 -> saldo $0 y saldo a favor $10.000
        nc_mix = ElectronicNote.objects.create(
            company=self.company, environment="sandbox", note_type=ElectronicNote.TYPE_CREDIT,
            source_invoice=inv, source_invoice_number="FEV-MIX-100", source_invoice_cufe=inv.cufe,
            source_invoice_date=date.today(), correction_code="1", correction_name="Devolución mixta",
            customer=self.customer, customer_name=self.customer.company_name, customer_dni=self.customer.dni,
            total=Decimal("60000.00"), status=ElectronicNote.STATUS_VALIDATED, fiscal_number="NC-MIX-1",
        )
        apply_electronic_note_to_receivable(nc_mix)
        acc.refresh_from_db()
        self.assertEqual(acc.balance_due, Decimal("0.00"))
        self.assertEqual(acc.credit_balance, Decimal("10000.00"))

        # Nota débito posterior de $15.000 -> absorbe saldo a favor y deja saldo $5.000
        nd_mix = ElectronicNote.objects.create(
            company=self.company, environment="sandbox", note_type=ElectronicNote.TYPE_DEBIT,
            source_invoice=inv, source_invoice_number="FEV-MIX-100", source_invoice_cufe=inv.cufe,
            source_invoice_date=date.today(), correction_code="1", correction_name="Cargo adicional",
            customer=self.customer, customer_name=self.customer.company_name, customer_dni=self.customer.dni,
            total=Decimal("15000.00"), status=ElectronicNote.STATUS_VALIDATED, fiscal_number="ND-MIX-1",
        )
        apply_electronic_note_to_receivable(nd_mix)
        acc.refresh_from_db()
        self.assertEqual(acc.balance_due, Decimal("5000.00"))
        self.assertEqual(acc.credit_balance, Decimal("0.00"))

        # Factura totalmente pagada en efectivo NO genera cartera aunque payment_terms dijera credit
        cash_only = SalesInvoice.objects.create(
            company=self.company, customer=self.customer, customer_name=self.customer.company_name,
            customer_dni=self.customer.dni, environment="sandbox", status=SalesInvoice.STATUS_VALIDATED,
            payment_terms=SalesInvoice.PAYMENT_CREDIT, fiscal_number="FEV-CASH-MISLABELED",
            total=Decimal("50000.00"), issued_at=timezone.now(), validated_at=timezone.now(),
        )
        SalesInvoicePayment.objects.create(
            invoice=cash_only, payment_method_id=SalesInvoicePayment.METHOD_CASH,
            means_payment_id=10, means_payment_name="Efectivo", value_paid=Decimal("50000.00"),
        )
        self.assertIsNone(ensure_receivable_for_invoice(cash_only))

    def test_strict_filter_validation_returns_400_not_500(self):
        bad_queries = [
            "date_from=not-a-date",
            "date_to=2026-99-99",
            "date_from=2026-12-31&date_to=2026-01-01",
            "customer_id=not-a-uuid",
            "location_id=not-a-number",
            "location_id=0",
            "status=inventado",
            "sort=drop_table",
            "page=abc",
            "page=0",
            "page_size=500",
        ]
        for q in bad_queries:
            res = self.client.get(f"/api/receivables/accounts/?company_id={self.company.id}&{q}")
            self.assertEqual(res.status_code, 400, f"Debió devolver 400 para '{q}', obtuvo {res.status_code}: {res.data}")

        # Summary también valida rango invertido y fecha inválida
        self.assertEqual(
            self.client.get(f"/api/receivables/summary/?company_id={self.company.id}&date_from=mal").status_code, 400
        )
        self.assertEqual(
            self.client.get(
                f"/api/receivables/summary/?company_id={self.company.id}&date_from=2026-12-31&date_to=2026-01-01"
            ).status_code,
            400,
        )

    def test_strict_idempotency_fingerprint_and_no_truncation_collisions(self):
        inv = self._make_credit_invoice(total="100000.00", fiscal_number="FEV-IDEM-1")
        acc = ensure_receivable_for_invoice(inv)
        long_prefix = "k" * 200
        key_a = f"{long_prefix}-A"
        key_b = f"{long_prefix}-B"

        base_payload = {
            "amount": "20000.00",
            "payment_date": timezone.localdate().isoformat(),
            "means_payment_id": 10,
            "reference": "REF-1",
            "notes": "Obs 1",
            "idempotency_key": key_a,
        }
        r1 = self.client.post(f"/api/receivables/accounts/{acc.id}/payments/?company_id={self.company.id}", base_payload, format="json")
        self.assertEqual(r1.status_code, 201)

        # Misma clave, exactamente mismos datos -> 200 sin duplicar
        r_same = self.client.post(f"/api/receivables/accounts/{acc.id}/payments/?company_id={self.company.id}", base_payload, format="json")
        self.assertEqual(r_same.status_code, 200)
        self.assertFalse(r_same.data["created"])
        self.assertEqual(r_same.data["payment"]["id"], r1.data["payment"]["id"])

        # Misma clave cambiando referencia, nota, medio o fecha -> 409 conflicto
        for mut in (
            {"reference": "REF-2"},
            {"notes": "Obs 2"},
            {"means_payment_id": 47},
            {"payment_date": (timezone.localdate() - timedelta(days=1)).isoformat()},
            {"amount": "25000.00"},
        ):
            r_mut = self.client.post(
                f"/api/receivables/accounts/{acc.id}/payments/?company_id={self.company.id}",
                {**base_payload, **mut},
                format="json",
            )
            self.assertEqual(r_mut.status_code, 409, f"Debió devolver 409 al cambiar {mut}")

        # Clave larga distinta solo después del carácter 200 NO colisiona (SHA-256)
        r_b = self.client.post(
            f"/api/receivables/accounts/{acc.id}/payments/?company_id={self.company.id}",
            {**base_payload, "idempotency_key": key_b},
            format="json",
        )
        self.assertEqual(r_b.status_code, 201)
        self.assertNotEqual(r_b.data["payment"]["id"], r1.data["payment"]["id"])

    def test_sync_issue_recovery_and_reconcile_command_dry_run_and_historical_review(self):
        import io
        import json
        from django.core.management import call_command
        from apps.receivables.models import ReceivableSyncIssue
        from apps.receivables.services import record_receivable_sync_issue, retry_pending_sync_issues

        inv_hist = self._make_credit_invoice(total="80000.00", fiscal_number="FEV-HIST-1")
        # 1) Dry-run reporta la factura histórica para revisión manual, NO la crea automáticamente
        out_dry = io.StringIO()
        call_command("reconcile_receivables", "--company-id", str(self.company.id), "--environment", "sandbox", stdout=out_dry)
        rep_dry = json.loads(out_dry.getvalue())
        self.assertEqual(rep_dry["mode"], "dry_run")
        self.assertEqual(len(rep_dry["historical_review_required"]), 1)
        self.assertFalse(ReceivableAccount.objects.filter(invoice=inv_hist).exists())

        # 2) Registrar fallo de sincronización -> visible en API y recuperable idempotentemente
        record_receivable_sync_issue(
            company=self.company,
            event_type=ReceivableSyncIssue.EVENT_INVOICE_CREATED,
            source_key=f"invoice:{inv_hist.id}",
            source_id=str(inv_hist.id),
            source_number="FEV-HIST-1",
            error="Fallo temporal simulado",
        )
        r_issues = self.client.get(f"/api/receivables/sync-issues/?company_id={self.company.id}")
        self.assertEqual(r_issues.status_code, 200)
        self.assertEqual(r_issues.data["count"], 1)

        retry_res = retry_pending_sync_issues(company=self.company, environment="sandbox", actor=self.owner)
        self.assertEqual(retry_res["resolved"], 1)
        self.assertEqual(retry_res["failed"], 0)
        self.assertTrue(ReceivableAccount.objects.filter(invoice=inv_hist).exists())
        self.assertEqual(
            ReceivableSyncIssue.objects.filter(company=self.company, status=ReceivableSyncIssue.STATUS_PENDING).count(),
            0,
        )

    def test_pos_credit_payment_method_remains_explicitly_blocked(self):
        from apps.pos.checkout_services import PosError, save_pos_payment_method

        with self.assertRaises(PosError) as ctx:
            save_pos_payment_method(
                company=self.company,
                data={"name": "Crédito POS", "code": "CRED", "payment_method_id": 2, "means_payment_id": 10},
            )
        self.assertEqual(ctx.exception.code, "credit_reserved")

    def test_pos_credit_payment_method_remains_explicitly_blocked(self):
        from apps.pos.checkout_services import PosError, save_pos_payment_method

        with self.assertRaises(PosError) as ctx:
            save_pos_payment_method(
                company=self.company,
                data={"name": "Crédito POS", "code": "CRED", "payment_method_id": 2, "means_payment_id": 10},
            )
        self.assertEqual(ctx.exception.code, "credit_reserved")

    def test_payment_requires_idempotency_key(self):
        inv = self._make_credit_invoice(total="100000.00", fiscal_number="FEV-IDEM-REQ")
        acc = ensure_receivable_for_invoice(inv)

        # Sin clave en body ni header -> 400
        r_missing = self.client.post(
            f"/api/receivables/accounts/{acc.id}/payments/?company_id={self.company.id}",
            {"amount": "10000.00", "payment_date": timezone.localdate().isoformat(), "means_payment_id": 10},
            format="json",
        )
        self.assertEqual(r_missing.status_code, 400)
        self.assertEqual(r_missing.data["code"], "idempotency_key_required")

        # Clave solo espacios -> 400
        r_blank = self.client.post(
            f"/api/receivables/accounts/{acc.id}/payments/?company_id={self.company.id}",
            {
                "amount": "10000.00",
                "payment_date": timezone.localdate().isoformat(),
                "means_payment_id": 10,
                "idempotency_key": "   ",
            },
            format="json",
        )
        self.assertEqual(r_blank.status_code, 400)
        self.assertEqual(r_blank.data["code"], "idempotency_key_required")

        # Header y body diferentes -> 400
        r_mismatch = self.client.post(
            f"/api/receivables/accounts/{acc.id}/payments/?company_id={self.company.id}",
            {
                "amount": "10000.00",
                "payment_date": timezone.localdate().isoformat(),
                "means_payment_id": 10,
                "idempotency_key": "body-key",
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY="header-key",
        )
        self.assertEqual(r_mismatch.status_code, 400)
        self.assertEqual(r_mismatch.data["code"], "idempotency_key_mismatch")
        self.assertEqual(CustomerPayment.objects.filter(company=self.company).count(), 0)

        # Llamada directa al servicio sin clave -> ReceivableError
        with self.assertRaises(ReceivableError) as ctx:
            register_payment(
                company=self.company,
                account_id=acc.id,
                amount_raw="10000.00",
                payment_date_raw=timezone.localdate(),
                means_payment_id=10,
                idempotency_key=None,
                actor=self.owner,
            )
        self.assertEqual(ctx.exception.code, "idempotency_key_required")

        # Solo por header HTTP funciona e idempotencia evita duplicados
        r_hdr1 = self.client.post(
            f"/api/receivables/accounts/{acc.id}/payments/?company_id={self.company.id}",
            {"amount": "10000.00", "payment_date": timezone.localdate().isoformat(), "means_payment_id": 10},
            format="json",
            HTTP_IDEMPOTENCY_KEY="hdr-only-key",
        )
        r_hdr2 = self.client.post(
            f"/api/receivables/accounts/{acc.id}/payments/?company_id={self.company.id}",
            {"amount": "10000.00", "payment_date": timezone.localdate().isoformat(), "means_payment_id": 10},
            format="json",
            HTTP_IDEMPOTENCY_KEY="hdr-only-key",
        )
        self.assertEqual(r_hdr1.status_code, 201)
        self.assertEqual(r_hdr2.status_code, 200)
        self.assertFalse(r_hdr2.data["created"])
        self.assertEqual(CustomerPayment.objects.filter(company=self.company).count(), 1)

    def test_reconciliation_pending_dependency_credit_note_exact_case(self):
        # Caso reproducido: factura a crédito $100.000 sin ReceivableAccount y NC validada $20.000
        inv = self._make_credit_invoice(total="100000.00", fiscal_number="FEV-DEP-NC")
        nc = ElectronicNote.objects.create(
            company=self.company,
            environment="sandbox",
            note_type=ElectronicNote.TYPE_CREDIT,
            source_invoice=inv,
            source_invoice_number=inv.fiscal_number,
            source_invoice_cufe=inv.cufe,
            source_invoice_date=date.today(),
            correction_code="1",
            correction_name="Devolución parcial",
            customer=self.customer,
            customer_name=self.customer.company_name,
            customer_dni=self.customer.dni,
            total=Decimal("20000.00"),
            status=ElectronicNote.STATUS_VALIDATED,
            fiscal_number="NC-DEP-1",
            validated_at=timezone.now(),
        )

        # 1) Aplicar NC antes de que exista la cuenta: NO crea deuda histórica y deja dependencia pendiente
        self.assertIsNone(apply_electronic_note_to_receivable(nc, actor=self.owner))
        self.assertFalse(ReceivableAccount.objects.filter(invoice=inv).exists())
        issue = ReceivableSyncIssue.objects.get(source_key=f"note:{nc.id}")
        self.assertEqual(issue.status, ReceivableSyncIssue.STATUS_PENDING)

        # 2) Reintentar mientras NO existe la cuenta: NO debe marcar la incidencia como resuelta
        retry_before = retry_pending_sync_issues(company=self.company, environment="sandbox", actor=self.owner)
        self.assertEqual(retry_before["resolved"], 0)
        self.assertEqual(retry_before["pending_dependency"], 1)
        self.assertEqual(retry_before["details"][0]["result"], SYNC_PENDING_DEPENDENCY)
        issue.refresh_from_db()
        self.assertEqual(issue.status, ReceivableSyncIssue.STATUS_PENDING)
        self.assertEqual(issue.attempts, 2)
        self.assertFalse(ReceivableAccount.objects.filter(invoice=inv).exists())

        # 3) Recuperar la cuenta: aplica la NC pendiente una sola vez -> saldo $80.000 (NO $100.000)
        acc = ensure_receivable_for_invoice(inv, actor=self.owner)
        self.assertIsNotNone(acc)
        acc.refresh_from_db()
        self.assertEqual(acc.original_amount, Decimal("100000.00"))
        self.assertEqual(acc.credit_adjustments_total, Decimal("20000.00"))
        self.assertEqual(acc.balance_due, Decimal("80000.00"))
        self.assertEqual(ReceivableAdjustment.objects.filter(account=acc).count(), 1)
        issue.refresh_from_db()
        self.assertEqual(issue.status, ReceivableSyncIssue.STATUS_RESOLVED)

        # 4) Reintentos repetidos -> already_applied sin duplicar; saldo sigue $80.000
        again = sync_electronic_note_to_receivable(nc, actor=self.owner)
        self.assertEqual(again.status, SYNC_ALREADY_APPLIED)
        retry_after = retry_pending_sync_issues(company=self.company, environment="sandbox", actor=self.owner)
        self.assertEqual(retry_after["resolved"], 0)
        self.assertEqual(ReceivableAdjustment.objects.filter(account=acc).count(), 1)
        acc.refresh_from_db()
        self.assertEqual(acc.balance_due, Decimal("80000.00"))
        # Documento fiscal original intacto
        self.assertEqual(inv.payments.count(), 1)
        self.assertEqual(inv.payments.first().value_paid, Decimal("100000.00"))

    def test_reconciliation_pending_dependency_debit_note_and_pos_return_and_inverted_order(self):
        # Factura a crédito $100.000 sin cuenta inicial
        inv = self._make_credit_invoice(total="100000.00", fiscal_number="FEV-DEP-ALL")
        nd = ElectronicNote.objects.create(
            company=self.company,
            environment="sandbox",
            note_type=ElectronicNote.TYPE_DEBIT,
            source_invoice=inv,
            source_invoice_number=inv.fiscal_number,
            source_invoice_cufe=inv.cufe,
            source_invoice_date=date.today(),
            correction_code="1",
            correction_name="Interés mora",
            customer=self.customer,
            customer_name=self.customer.company_name,
            customer_dni=self.customer.dni,
            total=Decimal("20000.00"),
            status=ElectronicNote.STATUS_VALIDATED,
            fiscal_number="ND-DEP-1",
            validated_at=timezone.now(),
        )
        est = PosEstablishment.objects.create(
            company=self.company, name="Sede Dep", code="EDEP", warehouse=self.wh, default_location=self.loc
        )
        reg = PosRegister.objects.create(
            company=self.company, establishment=est, location=self.loc, name="Caja Dep", terminal_number="009"
        )
        shift = PosShift.objects.create(company=self.company, register=reg, cashier=self.owner)
        sale = PosSale.objects.create(
            company=self.company,
            environment="sandbox",
            establishment=est,
            register=reg,
            shift=shift,
            cashier=self.owner,
            sales_invoice=inv,
            total=Decimal("100000.00"),
            fiscal_status=PosSale.FISCAL_ACCEPTED,
        )
        pos_ret = PosReturn.objects.create(
            company=self.company,
            environment="sandbox",
            original_sale=sale,
            establishment=est,
            register=reg,
            shift=shift,
            cashier=self.owner,
            electronic_note=None,
            fiscal_status=PosSale.FISCAL_ACCEPTED,
            total=Decimal("15000.00"),
            idempotency_key=uuid.uuid4(),
            fiscal_validated_at=timezone.now(),
        )

        # Llegan primero ND y devolución POS -> ambas quedan pending_dependency sin crear cuenta
        nd_out = sync_electronic_note_to_receivable(nd, actor=self.owner)
        ret_out = sync_pos_return_to_receivable(pos_ret, actor=self.owner)
        self.assertEqual(nd_out.status, SYNC_PENDING_DEPENDENCY)
        self.assertEqual(ret_out.status, SYNC_PENDING_DEPENDENCY)
        self.assertFalse(ReceivableAccount.objects.filter(invoice=inv).exists())

        # Reintento antes de existir factura pendiente: siguen pendientes
        r_wait = retry_pending_sync_issues(company=self.company, environment="sandbox", actor=self.owner)
        self.assertEqual(r_wait["resolved"], 0)
        self.assertEqual(r_wait["pending_dependency"], 2)

        # Orden invertido: se agrega después la incidencia de la factura y se reintenta todo junto
        record_receivable_sync_issue(
            company=self.company,
            event_type=ReceivableSyncIssue.EVENT_INVOICE_CREATED,
            source_key=f"invoice:{inv.id}",
            source_id=str(inv.id),
            source_number=inv.fiscal_number,
            error="Fallo temporal inicial",
        )
        r_recover = retry_pending_sync_issues(company=self.company, environment="sandbox", actor=self.owner)
        self.assertEqual(r_recover["failed"], 0)
        self.assertEqual(r_recover["pending_dependency"], 0)
        self.assertEqual(r_recover["applied"], 3)
        self.assertEqual(r_recover["resolved"], 3)

        acc = ReceivableAccount.objects.get(invoice=inv)
        # 100.000 + ND 20.000 - devolución POS 15.000 = 105.000
        self.assertEqual(acc.debit_adjustments_total, Decimal("20000.00"))
        self.assertEqual(acc.credit_adjustments_total, Decimal("15000.00"))
        self.assertEqual(acc.balance_due, Decimal("105000.00"))
        self.assertEqual(ReceivableAdjustment.objects.filter(account=acc).count(), 2)

        # Repetir ND y devolución POS -> already_applied sin duplicar
        self.assertEqual(sync_electronic_note_to_receivable(nd, actor=self.owner).status, SYNC_ALREADY_APPLIED)
        self.assertEqual(sync_pos_return_to_receivable(pos_ret, actor=self.owner).status, SYNC_ALREADY_APPLIED)
        self.assertEqual(ReceivableAdjustment.objects.filter(account=acc).count(), 2)
        acc.refresh_from_db()
        self.assertEqual(acc.balance_due, Decimal("105000.00"))

    def test_reconciliation_missing_origin_not_applicable_and_company_isolation(self):
        # 1) Origen inexistente y source_id inválido NO se marcan como resueltos
        missing_inv_id = str(uuid.uuid4())
        missing_note_id = str(uuid.uuid4())
        missing_ret_id = str(uuid.uuid4())
        record_receivable_sync_issue(
            company=self.company,
            event_type=ReceivableSyncIssue.EVENT_INVOICE_CREATED,
            source_key=f"invoice:{missing_inv_id}",
            source_id=missing_inv_id,
            source_number="FEV-GHOST",
            error="No existe aún",
        )
        record_receivable_sync_issue(
            company=self.company,
            event_type=ReceivableSyncIssue.EVENT_CREDIT_NOTE,
            source_key=f"note:{missing_note_id}",
            source_id=missing_note_id,
            source_number="NC-GHOST",
            error="No existe aún",
        )
        record_receivable_sync_issue(
            company=self.company,
            event_type=ReceivableSyncIssue.EVENT_POS_RETURN,
            source_key=f"pos_return:{missing_ret_id}",
            source_id=missing_ret_id,
            source_number="DEV-GHOST",
            error="No existe aún",
        )
        record_receivable_sync_issue(
            company=self.company,
            event_type=ReceivableSyncIssue.EVENT_CREDIT_NOTE,
            source_key="note:bad-uuid",
            source_id="no-es-uuid",
            source_number="NC-BAD",
            error="ID inválido",
        )
        r_missing = retry_pending_sync_issues(company=self.company, environment="sandbox", actor=self.owner)
        self.assertEqual(r_missing["resolved"], 0)
        self.assertEqual(r_missing["pending_dependency"], 4)
        self.assertEqual(
            ReceivableSyncIssue.objects.filter(company=self.company, status=ReceivableSyncIssue.STATUS_PENDING).count(),
            4,
        )

        # 2) Nota crédito sobre factura 100% contado -> not_applicable (y resuelve si estaba pendiente)
        cash_inv = self._make_credit_invoice(total="50000.00", payment_terms=SalesInvoice.PAYMENT_CASH, fiscal_number="FEV-CASH-NA")
        self.assertEqual(sync_receivable_for_invoice(cash_inv).status, SYNC_NOT_APPLICABLE)
        nc_cash = ElectronicNote.objects.create(
            company=self.company,
            environment="sandbox",
            note_type=ElectronicNote.TYPE_CREDIT,
            source_invoice=cash_inv,
            source_invoice_number=cash_inv.fiscal_number,
            source_invoice_cufe=cash_inv.cufe,
            source_invoice_date=date.today(),
            correction_code="1",
            correction_name="Devolución contado",
            customer=self.customer,
            customer_name=self.customer.company_name,
            customer_dni=self.customer.dni,
            total=Decimal("10000.00"),
            status=ElectronicNote.STATUS_VALIDATED,
            fiscal_number="NC-CASH-1",
        )
        self.assertEqual(sync_electronic_note_to_receivable(nc_cash).status, SYNC_NOT_APPLICABLE)
        self.assertFalse(ReceivableSyncIssue.objects.filter(source_key=f"note:{nc_cash.id}").exists())

        # 3) Aislamiento entre empresas: NC de other_company apuntando a factura de self.company NO altera saldo ajeno
        own_inv = self._make_credit_invoice(total="100000.00", fiscal_number="FEV-ISO-OWN")
        own_acc = ensure_receivable_for_invoice(own_inv)
        cross_nc = ElectronicNote.objects.create(
            company=self.other_company,
            environment="sandbox",
            note_type=ElectronicNote.TYPE_CREDIT,
            source_invoice=own_inv,
            source_invoice_number=own_inv.fiscal_number,
            source_invoice_cufe=own_inv.cufe,
            source_invoice_date=date.today(),
            correction_code="1",
            correction_name="Cruce empresa",
            customer_name="Otro",
            customer_dni="999",
            total=Decimal("50000.00"),
            status=ElectronicNote.STATUS_VALIDATED,
            fiscal_number="NC-CROSS-1",
        )
        cross_out = sync_electronic_note_to_receivable(cross_nc)
        self.assertEqual(cross_out.status, SYNC_PENDING_DEPENDENCY)
        own_acc.refresh_from_db()
        self.assertEqual(own_acc.balance_due, Decimal("100000.00"))
        self.assertEqual(ReceivableAdjustment.objects.filter(account=own_acc).count(), 0)
        self.assertEqual(
            ReceivableSyncIssue.objects.get(source_key=f"note:{cross_nc.id}").status,
            ReceivableSyncIssue.STATUS_PENDING,
        )

    def test_cors_preflight_allows_idempotency_key_and_company_header(self):
        inv = self._make_credit_invoice(total="10000.00", fiscal_number="FEV4")
        acc = ensure_receivable_for_invoice(inv)
        from django.test import override_settings

        with override_settings(CORS_ALLOWED_ORIGINS=["https://nuvvi.cloud"]):
            resp = self.client.options(
                f"/api/receivables/accounts/{acc.id}/payments/",
                HTTP_ORIGIN="https://nuvvi.cloud",
                HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
                HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization,content-type,idempotency-key,x-company-id",
            )
        self.assertEqual(resp.status_code, 200)
        allow_headers = str(resp.get("Access-Control-Allow-Headers", "")).lower()
        self.assertIn("idempotency-key", allow_headers)
        self.assertIn("x-company-id", allow_headers)
        self.assertEqual(resp.get("Access-Control-Allow-Origin"), "https://nuvvi.cloud")

    def test_location_integer_filter_and_combined_filters(self):
        loc2 = StorageLocation.objects.create(
            company=self.company, warehouse=self.wh, name="Sede Norte", code="LOCN"
        )
        inv1 = self._make_credit_invoice(total="10000.00", fiscal_number="FEV-LOC1")
        inv1.location = self.loc
        inv1.save(update_fields=["location"])
        ensure_receivable_for_invoice(inv1)

        inv2 = self._make_credit_invoice(total="20000.00", fiscal_number="FEV-LOC2")
        inv2.location = loc2
        inv2.save(update_fields=["location"])
        ensure_receivable_for_invoice(inv2)

        # Filtro entero real de StorageLocation (no UUID)
        res = self.client.get(f"/api/receivables/accounts/?company_id={self.company.id}&location_id={self.loc.id}")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["count"], 1)
        self.assertEqual(res.data["results"][0]["source_number"], "FEV-LOC1")

        # Filtros combinados: sede + cliente + estado + búsqueda + fechas + ordenamiento
        today_iso = timezone.localdate().isoformat()
        far_iso = (timezone.localdate() + timedelta(days=60)).isoformat()
        res_combo = self.client.get(
            f"/api/receivables/accounts/?company_id={self.company.id}"
            f"&location_id={loc2.id}&customer_id={self.customer.id}&status=pending"
            f"&query=FEV-LOC2&date_from={today_iso}&date_to={far_iso}&sort=-balance_due"
        )
        self.assertEqual(res_combo.status_code, 200, res_combo.data)
        self.assertEqual(res_combo.data["count"], 1)
        self.assertEqual(res_combo.data["results"][0]["source_number"], "FEV-LOC2")

        # Valores inválidos para location_id devuelven 400
        for bad_loc in ("not-a-number", "0", "-7", str(uuid.uuid4())):
            r_bad = self.client.get(f"/api/receivables/accounts/?company_id={self.company.id}&location_id={bad_loc}")
            self.assertEqual(r_bad.status_code, 400, f"Debió rechazar location_id={bad_loc}")

    def test_historical_fev2_reconciliation_idempotent_and_sync_endpoint(self):
        from apps.receivables.services import reconcile_historical_credit_invoices

        # FEV2: subtotal bruto $30.000, descuento $3.000, neto $27.000, IVA $0, total $27.000
        fev2 = SalesInvoice.objects.create(
            company=self.company,
            customer=self.customer,
            customer_name=self.customer.company_name,
            customer_dni=self.customer.dni,
            location=self.loc,
            environment="sandbox",
            status=SalesInvoice.STATUS_VALIDATED,
            payment_terms=SalesInvoice.PAYMENT_CREDIT,
            credit_days=30,
            credit_due_date=timezone.localdate() + timedelta(days=30),
            fiscal_number="FEV2",
            cufe=f"cufe-{uuid.uuid4().hex}",
            subtotal_gross=Decimal("30000.00"),
            line_discount_total=Decimal("3000.00"),
            global_discount_total=Decimal("0.00"),
            subtotal_net=Decimal("27000.00"),
            tax_total=Decimal("0.00"),
            total=Decimal("27000.00"),
            issued_at=timezone.now(),
            validated_at=timezone.now(),
            created_by=self.owner,
        )
        SalesInvoicePayment.objects.create(
            invoice=fev2,
            payment_method_id=SalesInvoicePayment.METHOD_CREDIT,
            means_payment_id=10,
            means_payment_name="Efectivo",
            value_paid=Decimal("27000.00"),
            due_date=fev2.credit_due_date,
        )
        nc_fev2 = ElectronicNote.objects.create(
            company=self.company,
            environment="sandbox",
            note_type=ElectronicNote.TYPE_CREDIT,
            source_invoice=fev2,
            source_invoice_number="FEV2",
            source_invoice_cufe=fev2.cufe,
            source_invoice_date=date.today(),
            correction_code="1",
            correction_name="Ajuste histórico",
            customer=self.customer,
            customer_name=self.customer.company_name,
            customer_dni=self.customer.dni,
            total=Decimal("2000.00"),
            status=ElectronicNote.STATUS_VALIDATED,
            fiscal_number="NC-FEV2-1",
            validated_at=timezone.now(),
        )

        # Primera conciliación crea cuenta y aplica nota sin inventar abonos
        stats1 = reconcile_historical_credit_invoices(company=self.company, environment="sandbox")
        self.assertEqual(stats1["created"], 1)
        self.assertEqual(stats1["notes_applied"], 1)
        acc = ReceivableAccount.objects.get(invoice=fev2)
        self.assertEqual(acc.original_amount, Decimal("27000.00"))
        self.assertEqual(acc.credit_adjustments_total, Decimal("2000.00"))
        self.assertEqual(acc.balance_due, Decimal("25000.00"))
        self.assertEqual(CustomerPayment.objects.filter(company=self.company).count(), 0)
        self.assertEqual(fev2.payments.first().value_paid, Decimal("27000.00"))

        # Segunda ejecución es completamente idempotente
        stats2 = reconcile_historical_credit_invoices(company=self.company, environment="sandbox")
        self.assertEqual(stats2["created"], 0)
        self.assertEqual(stats2["notes_applied"], 0)
        self.assertEqual(ReceivableAdjustment.objects.filter(account=acc, source_key=f"note:{nc_fev2.id}").count(), 1)

        # Endpoint sync desde pestaña Cartera de factura
        fev_sync = self._make_credit_invoice(total="15000.00", fiscal_number="FEV-SYNC")
        r_sync = self.client.post(f"/api/receivables/by-invoice/{fev_sync.id}/sync/?company_id={self.company.id}")
        self.assertEqual(r_sync.status_code, 200)
        self.assertTrue(r_sync.data["has_receivable"])
        self.assertEqual(r_sync.data["account"]["balance_due"], "15000.00")

        # Aislamiento en sync endpoint
        other_client = APIClient()
        other_client.force_authenticate(self.other_owner)
        r_iso = other_client.post(f"/api/receivables/by-invoice/{fev_sync.id}/sync/?company_id={self.other_company.id}")
        self.assertEqual(r_iso.status_code, 404)

    def test_bogota_timezone_and_fev4_full_flow_with_es_co_receipt(self):
        from datetime import datetime, timezone as dt_timezone
        from unittest.mock import patch

        # 2026-12-30 03:43 UTC equivale a 2026-12-29 22:43 America/Bogota
        fake_utc = datetime(2026, 12, 30, 3, 43, 0, tzinfo=dt_timezone.utc)
        with patch("django.utils.timezone.now", return_value=fake_utc):
            self.assertEqual(timezone.localdate().isoformat(), "2026-12-29")

        # Flujo FEV4 por $10.000: abono $5.000 -> parcial ($5.000); sobrepago bloqueado; abono $5.000 -> pagado ($0); reverso -> $5.000
        fev4 = self._make_credit_invoice(total="10000.00", fiscal_number="FEV4")
        acc = ensure_receivable_for_invoice(fev4, actor=self.owner)
        pay_date = date(2026, 12, 29)

        p1 = self.client.post(
            f"/api/receivables/accounts/{acc.id}/payments/?company_id={self.company.id}",
            {"amount": "5000.00", "payment_date": pay_date.isoformat(), "means_payment_id": 10},
            format="json",
            HTTP_IDEMPOTENCY_KEY="fev4-pay-1",
        )
        self.assertEqual(p1.status_code, 201)
        self.assertEqual(p1.data["account"]["balance_due"], "5000.00")
        self.assertEqual(p1.data["account"]["status"], "partial")

        # Reintento idéntico por header -> 200 sin duplicar
        p1_dup = self.client.post(
            f"/api/receivables/accounts/{acc.id}/payments/?company_id={self.company.id}",
            {"amount": "5000.00", "payment_date": pay_date.isoformat(), "means_payment_id": 10},
            format="json",
            HTTP_IDEMPOTENCY_KEY="fev4-pay-1",
        )
        self.assertEqual(p1_dup.status_code, 200)
        self.assertFalse(p1_dup.data["created"])

        # Sobrepago rechazado
        p_over = self.client.post(
            f"/api/receivables/accounts/{acc.id}/payments/?company_id={self.company.id}",
            {"amount": "6000.00", "payment_date": pay_date.isoformat(), "means_payment_id": 10},
            format="json",
            HTTP_IDEMPOTENCY_KEY="fev4-over",
        )
        self.assertEqual(p_over.status_code, 400)

        # Segundo abono $5.000 -> Pagada
        p2 = self.client.post(
            f"/api/receivables/accounts/{acc.id}/payments/?company_id={self.company.id}",
            {"amount": "5000.00", "payment_date": pay_date.isoformat(), "means_payment_id": 10},
            format="json",
            HTTP_IDEMPOTENCY_KEY="fev4-pay-2",
        )
        self.assertEqual(p2.status_code, 201)
        self.assertEqual(p2.data["account"]["balance_due"], "0.00")
        self.assertEqual(p2.data["account"]["status"], "paid")

        # Comprobante con formato es-CO dd/mm/aaaa
        pay_obj = CustomerPayment.objects.get(id=p2.data["payment"]["id"])
        html_doc = render_collection_receipt_html(pay_obj)
        self.assertIn("29/12/2026", html_doc)

        # Reverso restaura $5.000 sin alterar documento fiscal ni cuota
        rev = self.client.post(
            f"/api/receivables/payments/{pay_obj.id}/reverse/?company_id={self.company.id}",
            {"reason": "Prueba reverso FEV4"},
            format="json",
        )
        self.assertEqual(rev.status_code, 200)
        self.assertEqual(rev.data["account"]["balance_due"], "5000.00")
        self.assertEqual(rev.data["account"]["status"], "partial")
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.consumed_documents, 1)

    def test_colombia_boundaries_timeline_and_migration_0004_repair(self):
        from datetime import datetime, timezone as dt_timezone
        from importlib import import_module
        from django.apps import apps
        from apps.receivables.services import to_bogota_date

        # Límites exactos America/Bogota (UTC-5):
        # 18:59 Bogota = 23:59 UTC (29/12)
        # 19:00 Bogota = 00:00 UTC del 30/12 -> DEBE seguir siendo 29/12
        # 23:59 Bogota = 04:59 UTC del 30/12 -> DEBE seguir siendo 29/12
        # 00:00 Bogota = 05:00 UTC del 30/12 -> DEBE pasar a 30/12
        self.assertEqual(to_bogota_date(datetime(2026, 12, 29, 23, 59, 0, tzinfo=dt_timezone.utc)), date(2026, 12, 29))
        self.assertEqual(to_bogota_date(datetime(2026, 12, 30, 0, 0, 0, tzinfo=dt_timezone.utc)), date(2026, 12, 29))
        self.assertEqual(to_bogota_date(datetime(2026, 12, 30, 4, 59, 59, tzinfo=dt_timezone.utc)), date(2026, 12, 29))
        self.assertEqual(to_bogota_date(datetime(2026, 12, 30, 5, 0, 0, tzinfo=dt_timezone.utc)), date(2026, 12, 30))

        # Factura emitida 29/12 20:30 Bogota (30/12 01:30 UTC) y reverso 29/12 22:43 Bogota (30/12 03:43 UTC)
        inv = self._make_credit_invoice(total="10000.00", fiscal_number="FEV-BOG-1")
        issued_utc = datetime(2026, 12, 30, 1, 30, 0, tzinfo=dt_timezone.utc)
        SalesInvoice.objects.filter(pk=inv.pk).update(issued_at=issued_utc, validated_at=issued_utc)
        inv.refresh_from_db()

        acc = ensure_receivable_for_invoice(inv, actor=self.owner)
        self.assertEqual(acc.issue_date, date(2026, 12, 29))

        # Simular registro histórico que se guardó erróneamente como 30/12 UTC
        ReceivableAccount.objects.filter(pk=acc.pk).update(issue_date=date(2026, 12, 30))

        pay, acc, _ = register_payment(
            company=self.company,
            account_id=acc.id,
            amount_raw="5000.00",
            payment_date_raw=date(2026, 12, 29),
            means_payment_id=10,
            idempotency_key="bog-pay-1",
            actor=self.owner,
        )
        pay, acc, rev = reverse_payment(
            company=self.company,
            payment_id=pay.id,
            reason="Reverso nocturno Colombia",
            actor=self.owner,
        )
        rev_utc = datetime(2026, 12, 30, 3, 43, 0, tzinfo=dt_timezone.utc)
        ReceivableReversal.objects.filter(pk=rev.pk).update(created_at=rev_utc)
        CustomerPayment.objects.filter(pk=pay.pk).update(reversed_at=rev_utc)

        # Reverso duplicado bloqueado -> 409
        r_dup_rev = self.client.post(
            f"/api/receivables/payments/{pay.id}/reverse/?company_id={self.company.id}",
            {"reason": "Segundo intento de reverso"},
            format="json",
        )
        self.assertEqual(r_dup_rev.status_code, 409)

        # Recibo de pago reversado muestra hora Colombia 29/12/2026 22:43
        pay.refresh_from_db()
        html_rev = render_collection_receipt_html(pay)
        self.assertIn("29/12/2026 22:43", html_rev)

        # API detail timeline devuelve 2026-12-29 para saldo inicial, abono y reverso (conservando UTC en `at`)
        detail_res = self.client.get(f"/api/receivables/accounts/{acc.id}/?company_id={self.company.id}")
        self.assertEqual(detail_res.status_code, 200)
        by_type = {ev["type"]: ev for ev in detail_res.data["timeline"]}
        self.assertEqual(by_type["invoice_issued"]["date"], "2026-12-29")
        self.assertEqual(by_type["payment"]["date"], "2026-12-29")
        self.assertEqual(by_type["reversal"]["date"], "2026-12-29")
        self.assertIn("2026-12-30T03:43", by_type["reversal"]["at"])

        # Migración 0004 repara issue_date desplazado sin tocar payment_date elegido ni documentos fiscales
        mig = import_module("apps.receivables.migrations.0004_fix_bogota_business_dates")
        mig.fix_bogota_business_dates(apps, None)
        acc.refresh_from_db()
        pay.refresh_from_db()
        self.assertEqual(acc.issue_date, date(2026, 12, 29))
        self.assertEqual(pay.payment_date, date(2026, 12, 29))

    def test_notes_after_prior_payments_never_produce_negative_balance(self):
        inv = self._make_credit_invoice(total="100000.00", fiscal_number="FEV-NOTE-PAID")
        acc = ensure_receivable_for_invoice(inv, actor=self.owner)
        # Abono previo de $60.000 -> saldo $40.000
        _, acc, _ = register_payment(
            company=self.company,
            account_id=acc.id,
            amount_raw="60000.00",
            payment_date_raw=date(2026, 12, 29),
            means_payment_id=47,
            idempotency_key="prior-pay-60k",
            actor=self.owner,
        )
        self.assertEqual(acc.balance_due, Decimal("40000.00"))

        # Nota crédito $50.000 -> saldo $0.00 y saldo a favor explícito $10.000 (nunca negativo)
        nc = ElectronicNote.objects.create(
            company=self.company,
            environment="sandbox",
            note_type=ElectronicNote.TYPE_CREDIT,
            source_invoice=inv,
            source_invoice_number=inv.fiscal_number,
            source_invoice_cufe=inv.cufe,
            source_invoice_date=date(2026, 12, 29),
            correction_code="1",
            correction_name="Descuento posterior",
            customer=self.customer,
            customer_name=self.customer.company_name,
            customer_dni=self.customer.dni,
            total=Decimal("50000.00"),
            status=ElectronicNote.STATUS_VALIDATED,
            fiscal_number="NC-PAID-1",
            validated_at=timezone.now(),
        )
        apply_electronic_note_to_receivable(nc, actor=self.owner)
        apply_electronic_note_to_receivable(nc, actor=self.owner)  # idempotente
        acc.refresh_from_db()
        self.assertEqual(acc.balance_due, Decimal("0.00"))
        self.assertEqual(acc.credit_balance, Decimal("10000.00"))
        self.assertEqual(acc.status, ReceivableAccount.STATUS_PAID)

        # Nota débito posterior de $15.000 -> absorbe saldo a favor y deja saldo $5.000
        nd = ElectronicNote.objects.create(
            company=self.company,
            environment="sandbox",
            note_type=ElectronicNote.TYPE_DEBIT,
            source_invoice=inv,
            source_invoice_number=inv.fiscal_number,
            source_invoice_cufe=inv.cufe,
            source_invoice_date=date(2026, 12, 29),
            correction_code="1",
            correction_name="Cargo adicional",
            customer=self.customer,
            customer_name=self.customer.company_name,
            customer_dni=self.customer.dni,
            total=Decimal("15000.00"),
            status=ElectronicNote.STATUS_VALIDATED,
            fiscal_number="ND-PAID-1",
            validated_at=timezone.now(),
        )
        apply_electronic_note_to_receivable(nd, actor=self.owner)
        acc.refresh_from_db()
        self.assertEqual(acc.balance_due, Decimal("5000.00"))
        self.assertEqual(acc.credit_balance, Decimal("0.00"))
        self.assertEqual(acc.status, ReceivableAccount.STATUS_PARTIAL)
        # Snapshot fiscal y cuota intactos
        self.assertEqual(inv.payments.first().value_paid, Decimal("100000.00"))
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.consumed_documents, 1)

