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
)
from apps.receivables.receipts import render_collection_receipt_html
from apps.receivables.services import (
    ReceivableError,
    apply_electronic_note_to_receivable,
    apply_pos_return_to_receivable,
    ensure_receivable_for_invoice,
    get_payment_means_options,
    register_payment,
    reverse_payment,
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

        # 4) Reintento idempotente con misma clave -> 200 sin duplicar
        res1_dup = self.client.post(
            f"/api/receivables/accounts/{acc1.id}/payments/?company_id={self.company.id}",
            {
                "amount": "30000.00",
                "payment_date": timezone.localdate().isoformat(),
                "means_payment_id": 10,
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
        for bad_amount in ("0", "-1000", "25000"):
            r_bad = self.client.post(
                f"/api/receivables/accounts/{acc1.id}/payments/?company_id={self.company.id}",
                {"amount": bad_amount, "payment_date": timezone.localdate().isoformat(), "means_payment_id": 10},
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
            {"amount": "1000.00", "payment_date": timezone.localdate().isoformat(), "means_payment_id": 10},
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
            {"amount": "1000.00", "payment_date": timezone.localdate().isoformat(), "means_payment_id": 10},
            format="json",
        )
        self.assertEqual(r_ro.status_code, 403)
