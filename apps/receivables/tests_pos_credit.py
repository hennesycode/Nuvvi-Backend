from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import uuid

from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.billing.models import SubscriptionModuleBalance
from apps.companies.models import Company
from apps.contacts.models import CommercialContact
from apps.inventory.models import InventoryUnit, Product, ProductVariant, StockBalance, StorageLocation, Warehouse
from apps.invoicing.models import SalesInvoicePayment
from apps.plans.models import Plan
from apps.pos.checkout_services import (
    PosError,
    confirm_pos_checkout,
    ensure_default_pos_payment_methods,
    get_or_create_pos_config,
)
from apps.pos.models import PosCashMovement, PosConfig, PosEstablishment, PosRegister, PosSale, PosShift
from apps.pos.returns_services import confirm_pos_return, get_sale_return_availability
from apps.receivables.models import CustomerPayment, ReceivableAccount, ReceivableAdjustment
from apps.receivables.receipts import render_collection_receipt_html
from apps.receivables.services import (
    ReceivableError,
    bogota_today,
    register_payment,
    reverse_payment,
)
from apps.subscriptions.models import Subscription
from apps.tenants.models import Tenant, TenantUser


class PosCreditCarteraIntegrationTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email="pos2d-owner@nuvvi.local", password="StrongPassword123!", full_name="Cajero 2D")
        self.tenant = Tenant.objects.create(name="Tenant POS 2D", status=Tenant.Status.ACTIVE)
        TenantUser.objects.create(tenant=self.tenant, user=self.owner, role=TenantUser.Role.OWNER, is_active=True)

        self.company = Company.objects.create(
            tenant=self.tenant,
            owner_user=self.owner,
            environment="sandbox",
            legal_name="POS CREDITO 2D SAS",
            nit="900555666",
            email="pos2d@nuvvi.local",
        )
        self.wh = Warehouse.objects.create(company=self.company, name="Bodega 2D", code="WH2D")
        self.loc = StorageLocation.objects.create(company=self.company, warehouse=self.wh, name="Sede 2D", code="LOC2D")
        self.est = PosEstablishment.objects.create(
            company=self.company, name="Establecimiento 2D", code="E2D", warehouse=self.wh, default_location=self.loc
        )
        self.reg = PosRegister.objects.create(
            company=self.company, establishment=self.est, location=self.loc, name="Caja 2D", terminal_number="020",
            resolution_number="18760000001", prefix="FEV",
        )
        self.cfg = get_or_create_pos_config(self.company)
        self.cfg.fev_resolution_number = "18760000001"
        self.cfg.fev_prefix = "FEV"
        self.cfg.save()
        self.methods = {m.code: m for m in ensure_default_pos_payment_methods(self.company)}

        self.shift1 = PosShift.objects.create(
            company=self.company,
            environment="sandbox",
            shift_number="T-001",
            register=self.reg,
            cashier=self.owner,
            opening_cash_amount=Decimal("50000.00"),
            expected_cash_amount=Decimal("50000.00"),
        )
        self.customer = CommercialContact.objects.create(
            tenant=self.tenant,
            contact_type=CommercialContact.TYPE_CUSTOMER,
            identity_document_id="1",
            company_name="Cliente Crédito 2D",
            dni="1030405060",
            email="cliente2d@nuvvi.local",
        )
        self.unit = InventoryUnit.objects.create(
            company=self.company, name="Unidad", code="94", matias_unit_id="70", quantity_precision=0
        )
        self.product = Product.objects.create(
            company=self.company, name="Producto 2D", unit=self.unit, tax_behavior=Product.TAX_EXCLUDED
        )
        self.variant = ProductVariant.objects.create(
            company=self.company,
            product=self.product,
            sku="SKU-2D-1",
            base_price=Decimal("20000.0000"),
            final_price=Decimal("20000.0000"),
            price_includes_tax=False,
            is_default=True,
        )
        StockBalance.objects.create(
            company=self.company, variant=self.variant, location=self.loc, quantity=Decimal("50.000")
        )
        plan = Plan.objects.create(code="POS2D-QA", name="Plan 2D")
        now = timezone.now()
        sub = Subscription.objects.create(
            tenant=self.tenant, plan=plan, status=Subscription.Status.ACTIVE,
            current_period_start=now - timedelta(days=1), current_period_end=now + timedelta(days=30),
        )
        self.balance = SubscriptionModuleBalance.objects.create(
            subscription=sub, tenant=self.tenant, company=self.company, company_nit_snapshot=self.company.nit,
            module=SubscriptionModuleBalance.Module.INVOICING, quota=50, consumed_documents=0, committed_documents=0,
            period_starts_at=now - timedelta(days=1), period_ends_at=now + timedelta(days=30),
            status=SubscriptionModuleBalance.Status.ACTIVE,
        )

    def _cart(self, *, qty="1", identified=True):
        return {
            "register_id": str(self.reg.id),
            "customer_id": str(self.customer.id) if identified else None,
            "customer_name": self.customer.company_name if identified else "Consumidor final",
            "customer_dni": self.customer.dni if identified else "222222222222",
            "lines": [{"product_id": self.product.id, "variant_id": self.variant.id, "quantity": qty, "unit_price": "20000"}],
        }

    def test_guards_credit_requires_fev_identified_customer_and_valid_due_date(self):
        # 1) Documento 20 (POS equivalente) rechazado para crédito
        with self.assertRaises(PosError) as ctx_mode:
            confirm_pos_checkout(
                company=self.company, register_id=str(self.reg.id), user=self.owner,
                idempotency_key=str(uuid.uuid4()), payments_input=[],
                document_mode=PosConfig.DOC_MODE_POS_EQUIVALENT,
                credit_amount="20000.00", credit_due_date=bogota_today() + timedelta(days=15),
                cart_payload=self._cart(), simulate=True,
            )
        self.assertEqual(ctx_mode.exception.code, "credit_requires_fev")

        # 2) Consumidor final rechazado para crédito
        with self.assertRaises(PosError) as ctx_cust:
            confirm_pos_checkout(
                company=self.company, register_id=str(self.reg.id), user=self.owner,
                idempotency_key=str(uuid.uuid4()), payments_input=[],
                document_mode=PosConfig.DOC_MODE_FEV,
                credit_amount="20000.00", credit_due_date=bogota_today() + timedelta(days=15),
                cart_payload=self._cart(identified=False), simulate=True,
            )
        self.assertEqual(ctx_cust.exception.code, "credit_customer_required")

        # 3) Fecha vencida en el pasado rechazada
        with self.assertRaises(PosError) as ctx_due:
            confirm_pos_checkout(
                company=self.company, register_id=str(self.reg.id), user=self.owner,
                idempotency_key=str(uuid.uuid4()), payments_input=[],
                document_mode=PosConfig.DOC_MODE_FEV,
                credit_amount="20000.00", credit_due_date=bogota_today() - timedelta(days=1),
                cart_payload=self._cart(), simulate=True,
            )
        self.assertEqual(ctx_due.exception.code, "invalid_due_date")

        # Nada alteró caja ni stock
        self.shift1.refresh_from_db()
        self.assertEqual(self.shift1.expected_cash_amount, Decimal("50000.00"))
        self.assertEqual(StockBalance.objects.get(variant=self.variant, location=self.loc).quantity, Decimal("50.000"))

    def test_cash_credit_and_mixed_sales_collection_shift_reversal_and_returns(self):
        due = bogota_today() + timedelta(days=30)

        # A) Venta $20.000 de CONTADO -> caja +$20.000 ($70.000), sin cartera
        res_cash = confirm_pos_checkout(
            company=self.company, register_id=str(self.reg.id), user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "20000.00"}],
            document_mode=PosConfig.DOC_MODE_FEV,
            cart_payload=self._cart(), simulate=True,
        )
        self.assertEqual(res_cash["sale"].payment_status, PosSale.PAYMENT_PAID)
        self.shift1.refresh_from_db()
        self.assertEqual(self.shift1.expected_cash_amount, Decimal("70000.00"))
        self.assertEqual(ReceivableAccount.objects.filter(company=self.company).count(), 0)

        # B) Venta $20.000 TOTALMENTE A CRÉDITO -> caja +$0 ($70.000), cartera $20.000
        idem_cred = str(uuid.uuid4())
        res_cred = confirm_pos_checkout(
            company=self.company, register_id=str(self.reg.id), user=self.owner,
            idempotency_key=idem_cred, payments_input=[],
            document_mode=PosConfig.DOC_MODE_FEV,
            credit_amount="20000.00", credit_due_date=due,
            cart_payload=self._cart(), simulate=True,
        )
        # Reintento idempotente no duplica venta, stock ni cartera
        res_cred_dup = confirm_pos_checkout(
            company=self.company, register_id=str(self.reg.id), user=self.owner,
            idempotency_key=idem_cred, payments_input=[],
            document_mode=PosConfig.DOC_MODE_FEV,
            credit_amount="20000.00", credit_due_date=due,
            cart_payload=self._cart(), simulate=True,
        )
        self.assertTrue(res_cred_dup["idempotent_replay"])
        sale_cred = res_cred["sale"]
        self.assertEqual(sale_cred.payment_status, PosSale.PAYMENT_CREDIT)
        self.assertEqual(sale_cred.paid_total, Decimal("0.00"))
        self.assertEqual(sale_cred.credit_total, Decimal("20000.00"))
        self.shift1.refresh_from_db()
        self.assertEqual(self.shift1.expected_cash_amount, Decimal("70000.00"))
        acc_cred = ReceivableAccount.objects.get(invoice_id=sale_cred.sales_invoice_id)
        self.assertEqual(acc_cred.pos_sale_id, sale_cred.id)
        self.assertEqual(acc_cred.balance_due, Decimal("20000.00"))
        self.assertEqual(acc_cred.initial_cash_paid, Decimal("0.00"))

        # C) Venta $20.000 MIXTA ($5.000 efectivo recibido, $15.000 crédito) -> caja +$5.000 ($75.000), cartera $15.000
        res_mix = confirm_pos_checkout(
            company=self.company, register_id=str(self.reg.id), user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "5000.00"}],
            document_mode=PosConfig.DOC_MODE_FEV,
            credit_amount="15000.00", credit_due_date=due,
            cart_payload=self._cart(), simulate=True,
        )
        sale_mix = res_mix["sale"]
        self.assertEqual(sale_mix.payment_status, PosSale.PAYMENT_PARTIAL)
        self.assertEqual(sale_mix.paid_total, Decimal("5000.00"))
        self.assertEqual(sale_mix.credit_total, Decimal("15000.00"))
        self.assertEqual(sale_mix.sales_invoice.payments.filter(payment_method_id=SalesInvoicePayment.METHOD_CASH).count(), 1)
        self.assertEqual(sale_mix.sales_invoice.payments.filter(payment_method_id=SalesInvoicePayment.METHOD_CREDIT).count(), 1)
        self.shift1.refresh_from_db()
        self.assertEqual(self.shift1.expected_cash_amount, Decimal("75000.00"))
        acc_mix = ReceivableAccount.objects.get(invoice_id=sale_mix.sales_invoice_id)
        self.assertEqual(acc_mix.original_invoice_total, Decimal("20000.00"))
        self.assertEqual(acc_mix.initial_cash_paid, Decimal("5000.00"))
        self.assertEqual(acc_mix.balance_due, Decimal("15000.00"))

        # D) Cerrar turno 1 y abrir turno 2 -> abono posterior de $5.000 entra al turno 2 (NO reabre turno 1)
        self.shift1.status = PosShift.STATUS_CLOSED
        self.shift1.closed_at = timezone.now()
        self.shift1.save(update_fields=["status", "closed_at"])
        shift2 = PosShift.objects.create(
            company=self.company, environment="sandbox", shift_number="T-002",
            register=self.reg, cashier=self.owner,
            opening_cash_amount=Decimal("20000.00"), expected_cash_amount=Decimal("20000.00"),
        )

        # Intentar abonar en turno 1 cerrado -> bloqueado 409
        with self.assertRaises(ReceivableError) as ctx_closed:
            register_payment(
                company=self.company, account_id=acc_mix.id, amount_raw="5000.00",
                payment_date_raw=bogota_today(), means_payment_id=10,
                idempotency_key="mix-pay-closed", collection_shift_id=self.shift1.id, actor=self.owner,
            )
        self.assertEqual(ctx_closed.exception.code, "shift_closed")

        # Abonar $5.000 en turno 2 abierto -> turno 2 += $5.000 ($25.000), cartera $10.000, turno 1 intacto
        pay_5k, acc_mix, _ = register_payment(
            company=self.company, account_id=acc_mix.id, amount_raw="5000.00",
            payment_date_raw=bogota_today(), means_payment_id=10,
            idempotency_key="mix-pay-5k", collection_shift_id=shift2.id, actor=self.owner,
        )
        shift2.refresh_from_db()
        self.shift1.refresh_from_db()
        self.assertEqual(shift2.expected_cash_amount, Decimal("25000.00"))
        self.assertEqual(self.shift1.expected_cash_amount, Decimal("75000.00"))
        self.assertEqual(acc_mix.balance_due, Decimal("10000.00"))
        self.assertEqual(pay_5k.collection_shift_id, shift2.id)
        self.assertEqual(PosCashMovement.objects.filter(shift=shift2, movement_type=PosCashMovement.TYPE_CASH_IN).count(), 1)

        # Comprobante incluye logo SVG NUVVI sin mencionar proveedor
        html_doc = render_collection_receipt_html(pay_5k)
        self.assertIn("<svg", html_doc)
        self.assertIn("NUVVI", html_doc)
        self.assertNotIn("MATIAS", html_doc.upper())

        # E) Reversar abono $5.000 en turno 2 abierto -> turno 2 vuelve a $20.000, cartera vuelve a $15.000
        pay_5k, acc_mix, _ = reverse_payment(
            company=self.company, payment_id=pay_5k.id, reason="Error de digitación QA", actor=self.owner
        )
        shift2.refresh_from_db()
        self.assertEqual(shift2.expected_cash_amount, Decimal("20000.00"))
        self.assertEqual(acc_mix.balance_due, Decimal("15000.00"))

        # F) Disponibilidad de devolución sobre venta mixta ($5.000 pagado, $15.000 crédito)
        avail = get_sale_return_availability(sale_mix)
        self.assertTrue(avail["is_credit_sale"])
        self.assertEqual(avail["real_paid_total"], "5000.00")
        self.assertEqual(avail["max_refundable_amount"], "5000.00")
        self.assertEqual(avail["receivable_balance_due"], "15000.00")

        # Intentar devolver $20.000 exigiendo $10.000 en efectivo (solo se pagaron $5.000) -> bloqueado 409
        with self.assertRaises(PosError) as ctx_over:
            confirm_pos_return(
                company=self.company, sale_id=str(sale_mix.id), register_id=str(self.reg.id), user=self.owner,
                idempotency_key=str(uuid.uuid4()), operation_kind="full_return", reason_code="2",
                reason_label="Anulación", notes="", lines_input=[],
                return_to_inventory=True, item_condition="good", confirm_refund_now=True,
                refunds_input=[{"payment_method_id": str(self.methods["CASH"].id), "amount": "10000.00"}],
                simulate=True,
            )
        self.assertEqual(ctx_over.exception.code, "over_refund_paid")

        # Devolución total $20.000 reintegrando SOLO los $5.000 realmente pagados -> caja $15.000, saldo $0, saldo a favor $0
        # Primero comprobamos stock (50 - 3 ventas = 47)
        self.assertEqual(StockBalance.objects.get(variant=self.variant, location=self.loc).quantity, Decimal("47.000"))
        ret_res = confirm_pos_return(
            company=self.company, sale_id=str(sale_mix.id), register_id=str(self.reg.id), user=self.owner,
            idempotency_key=str(uuid.uuid4()), operation_kind="full_return", reason_code="2",
            reason_label="Devolución total mixta", notes="", lines_input=[],
            return_to_inventory=True, item_condition="good", confirm_refund_now=True,
            refunds_input=[{"payment_method_id": str(self.methods["CASH"].id), "amount": "5000.00"}],
            simulate=True,
        )
        self.assertEqual(ret_res["pos_return"].refunded_total, Decimal("5000.00"))
        shift2.refresh_from_db()
        self.assertEqual(shift2.expected_cash_amount, Decimal("15000.00"))
        # Stock recuperado +1 -> 48
        self.assertEqual(StockBalance.objects.get(variant=self.variant, location=self.loc).quantity, Decimal("48.000"))
        # Verificar saldo y ajuste sin duplicación (si está ligada a ElectronicNote ya fue aplicada por esta)
        from apps.receivables.services import apply_electronic_note_to_receivable, apply_pos_return_to_receivable
        ret_obj = ret_res["pos_return"]
        if ret_obj.electronic_note_id:
            apply_electronic_note_to_receivable(ret_obj.electronic_note, actor=self.owner)
        else:
            apply_pos_return_to_receivable(ret_obj, actor=self.owner)
        acc_mix.refresh_from_db()
        self.assertEqual(acc_mix.balance_due, Decimal("0.00"))
        self.assertEqual(acc_mix.credit_balance, Decimal("0.00"))
        self.assertEqual(ReceivableAdjustment.objects.filter(account=acc_mix).count(), 1)
        # Los abonos y reversos NO consumieron cupo fiscal (solo 3 ventas + 1 devolución = 4)
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.consumed_documents, 4)

    def test_resolve_note_resolution_ignores_newer_pos_or_fev_snapshot_and_caches_provider(self):
        from unittest.mock import patch
        from apps.invoicing.models import ElectronicNote, NumberingRangeSnapshot
        from apps.invoicing.notes import resolve_note_resolution

        # Snapshot más antiguo sí contiene NC (type_document_id=5)
        NumberingRangeSnapshot.objects.create(
            company=self.company,
            environment="sandbox",
            document_type=5,
            kind=NumberingRangeSnapshot.KIND_RESOLUTIONS,
            success=True,
            payload={
                "resolutions": [
                    {
                        "type_document_id": 5,
                        "resolution_number": "18760005555",
                        "prefix": "NCFE",
                        "active": True,
                    }
                ]
            },
        )
        # Snapshot más reciente es de POS (type_document_id=20) -> NO debe ocultar la resolución NC
        NumberingRangeSnapshot.objects.create(
            company=self.company,
            environment="sandbox",
            document_type=20,
            kind=NumberingRangeSnapshot.KIND_RESOLUTIONS,
            success=True,
            payload={
                "resolutions": [
                    {
                        "type_document_id": 20,
                        "resolution_number": "18760009999",
                        "prefix": "DPOS",
                        "active": True,
                    }
                ]
            },
        )
        res = resolve_note_resolution(self.company, ElectronicNote.TYPE_CREDIT, allow_remote=False)
        self.assertEqual(res["resolution_number"], "18760005555")
        self.assertEqual(res["prefix"], "NCFE")

        # Si no hay snapshot NC, consulta /resolutions?active=1&limit=100 y cachea
        NumberingRangeSnapshot.objects.filter(company=self.company, document_type=5).delete()
        fake_conn = type("Conn", (), {"enabled": True, "encrypted_access_token": "tok"})()
        fake_link = type("Link", (), {"matias_client_uuid": "cli-123"})()
        with patch("apps.invoicing.notes._connection", return_value=(fake_conn, fake_link)), \
             patch("apps.invoicing.notes.decrypt_secret", return_value="plain"), \
             patch("apps.invoicing.notes.matias_request", return_value={
                 "ok": True,
                 "data": {"dataRecords": {"data": [
                     {"type_document_id": 5, "resolution_number": "18760007777", "prefix": "NC", "active": 1}
                 ]}},
             }) as mock_req:
            live = resolve_note_resolution(self.company, ElectronicNote.TYPE_CREDIT, allow_remote=True)
            self.assertEqual(live["resolution_number"], "18760007777")
            self.assertEqual(live["prefix"], "NC")
            called_ep = mock_req.call_args.args[1]
            self.assertIn("limit=100", called_ep)
            self.assertIn("active=1", called_ep)
            self.assertTrue(
                NumberingRangeSnapshot.objects.filter(
                    company=self.company, document_type=5, kind=NumberingRangeSnapshot.KIND_RESOLUTIONS, success=True
                ).exists()
            )

    def test_get_note_catalogs_never_returns_blank_reason_names(self):
        from unittest.mock import patch
        from apps.invoicing.notes import get_note_catalogs

        fake_conn = type("Conn", (), {"enabled": True, "encrypted_access_token": "tok"})()
        fake_link = type("Link", (), {"matias_client_uuid": "cli-123"})()
        with patch("apps.invoicing.notes._connection", return_value=(fake_conn, fake_link)), \
             patch("apps.invoicing.notes.decrypt_secret", return_value="plain"), \
             patch("apps.invoicing.notes.matias_request", return_value={
                 "ok": True,
                 "data": {"dataRecords": {"data": [
                     {"id": 1, "code": "1", "name": "", "type_document_id": 5},
                     {"id": 2, "code": "2", "description": "", "type_document_id": 5},
                     {"id": 3, "code": "3", "name": "Rebaja comercial", "type_document_id": 5},
                 ]}},
             }):
            cats = get_note_catalogs(self.company)
        for item in cats["credit_reasons"]:
            self.assertTrue(bool(str(item["name"]).strip()), f"Motivo sin nombre: {item}")
        names_by_code = {i["code"]: i["name"] for i in cats["credit_reasons"]}
        self.assertIn("Devolución parcial", names_by_code["1"])
        self.assertIn("Anulación", names_by_code["2"])
        self.assertEqual(names_by_code["3"], "Rebaja comercial")

    def test_fev_pos_return_blocks_when_nc_resolution_missing_without_side_effects(self):
        from unittest.mock import patch
        from apps.pos.models import PosReturn

        res_mix = confirm_pos_checkout(
            company=self.company, register_id=str(self.reg.id), user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "5000.00"}],
            document_mode=PosConfig.DOC_MODE_FEV,
            credit_amount="15000.00", credit_due_date=bogota_today() + timedelta(days=30),
            cart_payload=self._cart(), simulate=True,
        )
        sale_mix = res_mix["sale"]
        cash_before = PosShift.objects.get(pk=self.shift1.pk).expected_cash_amount
        stock_before = StockBalance.objects.get(variant=self.variant, location=self.loc).quantity
        consumed_before = SubscriptionModuleBalance.objects.get(pk=self.balance.pk).consumed_documents

        with patch("apps.invoicing.notes.resolve_note_resolution", return_value={"resolution_number": "", "prefix": ""}):
            with self.assertRaises(PosError) as ctx:
                confirm_pos_return(
                    company=self.company, sale_id=str(sale_mix.id), register_id=str(self.reg.id), user=self.owner,
                    idempotency_key=str(uuid.uuid4()), operation_kind="partial_return", reason_code="1",
                    reason_label="Devolución parcial", notes="", lines_input=[],
                    return_to_inventory=True, item_condition="good", confirm_refund_now=False,
                    refunds_input=[], simulate=False,
                )
        self.assertEqual(ctx.exception.code, "note_resolution_missing")
        self.assertEqual(PosReturn.objects.filter(original_sale=sale_mix).count(), 0)
        self.assertEqual(PosShift.objects.get(pk=self.shift1.pk).expected_cash_amount, cash_before)
        self.assertEqual(StockBalance.objects.get(variant=self.variant, location=self.loc).quantity, stock_before)
        self.assertEqual(SubscriptionModuleBalance.objects.get(pk=self.balance.pk).consumed_documents, consumed_before)

    def test_recover_uncertain_fev_pos_return_and_partial_then_remaining_return(self):
        from unittest.mock import patch
        from apps.invoicing.models import ElectronicNote, ElectronicNoteEmissionAttempt
        from apps.pos.models import PosReturn
        from apps.pos.returns_services import retry_or_reconcile_pos_return_fiscal

        # Venta mixta de 2 unidades x $10.000 ($5.000 efectivo + $15.000 cartera)
        cart_2u = {
            "register_id": str(self.reg.id),
            "customer_id": str(self.customer.id),
            "customer_name": self.customer.company_name,
            "customer_dni": self.customer.dni,
            "lines": [{"product_id": self.product.id, "variant_id": self.variant.id, "quantity": "2", "unit_price": "10000"}],
        }
        res_mix = confirm_pos_checkout(
            company=self.company, register_id=str(self.reg.id), user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "5000.00"}],
            document_mode=PosConfig.DOC_MODE_FEV,
            credit_amount="15000.00", credit_due_date=bogota_today() + timedelta(days=30),
            cart_payload=cart_2u, simulate=True,
        )
        sale_mix = res_mix["sale"]
        orig_line = sale_mix.lines.first()
        stock_after_sale = StockBalance.objects.get(variant=self.variant, location=self.loc).quantity
        self.assertEqual(stock_after_sale, Decimal("48.000"))

        # Devolución parcial 1 unidad ($10.000) que queda inicialmente INCIERTA (como DEV-000003)
        ret1_res = confirm_pos_return(
            company=self.company, sale_id=str(sale_mix.id), register_id=str(self.reg.id), user=self.owner,
            idempotency_key=str(uuid.uuid4()), operation_kind="partial_return", reason_code="1",
            reason_label="Devolución parcial", notes="Prueba DEV-000003",
            lines_input=[{"original_line_id": str(orig_line.id), "quantity": "1"}],
            return_to_inventory=True, item_condition="good", confirm_refund_now=False,
            refunds_input=[], simulate=True,
        )
        ret1 = ret1_res["pos_return"]
        note1 = ret1.electronic_note
        self.assertIsNotNone(note1)
        self.assertEqual(note1.correction_code, "1")
        self.assertEqual(note1.adjustment_kind, ElectronicNote.ADJUSTMENT_RETURN)

        # Simular estado histórico DEV-000003: incierta sin resolution_number y sin reintegro ni stock aplicado
        ElectronicNote.objects.filter(pk=note1.pk).update(
            status=ElectronicNote.STATUS_UNCERTAIN, fiscal_number="", cude="", prefix="",
            quota_state=ElectronicNote.QUOTA_RESERVED, validated_at=None,
            last_error="No se encontró una resolución de facturación activa para los datos proporcionados",
        )
        ElectronicNoteEmissionAttempt.objects.filter(note=note1).update(
            status=ElectronicNoteEmissionAttempt.STATUS_UNCERTAIN,
            message="No se encontró una resolución de facturación activa para los datos proporcionados",
            request_payload={"uuid": str(note1.client_uuid)},
        )
        PosReturn.objects.filter(pk=ret1.pk).update(
            fiscal_status=PosSale.FISCAL_UNCERTAIN, fiscal_number="", cude="",
            inventory_status=PosReturn.INV_PENDING, refund_status=PosReturn.REFUND_PENDING,
        )
        # Limpiar ajuste y movimiento previos para probar recuperación desde cero en estado incierto
        ReceivableAdjustment.objects.filter(source_key=f"note:{note1.id}").delete()
        from apps.receivables.services import recompute_account_balances
        acc = ReceivableAccount.objects.get(invoice_id=sale_mix.sales_invoice_id)
        recompute_account_balances(acc)
        self.assertEqual(acc.balance_due, Decimal("15000.00"))
        self.assertEqual(PosReturn.objects.filter(original_sale=sale_mix).count(), 1)
        self.assertEqual(ElectronicNote.objects.filter(source_invoice=sale_mix.sales_invoice).count(), 1)

        # Recuperar el MISMO DEV-000003 cuando el proveedor confirma ausencia -> reintenta con resolution_number + prefix
        with patch(
            "apps.invoicing.notes_emission.check_note_absent_upstream",
            return_value={"state": "absent", "lookups": [str(note1.client_uuid)], "message": "No existe en proveedor."},
        ):
            recovered = retry_or_reconcile_pos_return_fiscal(
                company=self.company, return_id=str(ret1.id), user=self.owner, simulate=True,
            )

        # NO se clonó PosReturn ni ElectronicNote
        self.assertEqual(PosReturn.objects.filter(original_sale=sale_mix).count(), 1)
        self.assertEqual(ElectronicNote.objects.filter(source_invoice=sale_mix.sales_invoice).count(), 1)
        self.assertEqual(recovered.id, ret1.id)
        self.assertEqual(recovered.fiscal_status, PosSale.FISCAL_ACCEPTED)
        self.assertEqual(recovered.refund_status, PosReturn.REFUND_NONE)
        note1.refresh_from_db()
        self.assertEqual(note1.prefix, "NC")
        last_attempt = note1.emission_attempts.order_by("-attempt_number").first()
        self.assertEqual(last_attempt.attempt_number, 2)
        self.assertEqual(last_attempt.request_payload.get("resolution_number"), "18760000001")
        self.assertEqual(last_attempt.request_payload.get("prefix"), "NC")

        # Saldo FEV6 baja $15.000 -> $5.000 sin retirar efectivo
        acc.refresh_from_db()
        self.assertEqual(acc.balance_due, Decimal("5000.00"))
        self.shift1.refresh_from_db()
        self.assertEqual(self.shift1.expected_cash_amount, Decimal("55000.00"))

        # Segunda devolución por la unidad restante ($10.000): máximo reintegrable es $5.000, saldo final $0
        avail2 = get_sale_return_availability(sale_mix)
        self.assertEqual(avail2["receivable_balance_due"], "5000.00")
        self.assertEqual(avail2["real_paid_total"], "5000.00")

        ret2_res = confirm_pos_return(
            company=self.company, sale_id=str(sale_mix.id), register_id=str(self.reg.id), user=self.owner,
            idempotency_key=str(uuid.uuid4()), operation_kind="partial_return", reason_code="1",
            reason_label="Devolución restante", notes="",
            lines_input=[{"original_line_id": str(orig_line.id), "quantity": "1"}],
            return_to_inventory=True, item_condition="good", confirm_refund_now=True,
            refunds_input=[{"payment_method_id": str(self.methods["CASH"].id), "amount": "5000.00"}],
            simulate=True,
        )
        self.assertEqual(ret2_res["pos_return"].fiscal_status, PosSale.FISCAL_ACCEPTED)
        acc.refresh_from_db()
        self.assertEqual(acc.balance_due, Decimal("0.00"))
        self.assertEqual(acc.credit_balance, Decimal("0.00"))
        self.shift1.refresh_from_db()
        self.assertEqual(self.shift1.expected_cash_amount, Decimal("50000.00"))

    def test_fiscal_recover_endpoint_real_persisted_uncertain_note_no_attribute_error(self):
        """Prueba el endpoint real POST /api/pos/returns/<id>/fiscal-recover/ sin mockear check_note_absent_upstream."""
        from unittest.mock import patch
        from rest_framework.test import APIClient
        from apps.invoicing.models import ElectronicNote, ElectronicNoteEmissionAttempt
        from apps.pos.models import PosReturn
        from apps.receivables.services import recompute_account_balances

        cart_2u = {
            "register_id": str(self.reg.id),
            "customer_id": str(self.customer.id),
            "customer_name": self.customer.company_name,
            "customer_dni": self.customer.dni,
            "lines": [{"product_id": self.product.id, "variant_id": self.variant.id, "quantity": "2", "unit_price": "10000"}],
        }
        res_mix = confirm_pos_checkout(
            company=self.company, register_id=str(self.reg.id), user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "5000.00"}],
            document_mode=PosConfig.DOC_MODE_FEV,
            credit_amount="15000.00", credit_due_date=bogota_today() + timedelta(days=30),
            cart_payload=cart_2u, simulate=True,
        )
        sale_mix = res_mix["sale"]
        orig_line = sale_mix.lines.first()
        ret1 = confirm_pos_return(
            company=self.company, sale_id=str(sale_mix.id), register_id=str(self.reg.id), user=self.owner,
            idempotency_key=str(uuid.uuid4()), operation_kind="partial_return", reason_code="1",
            reason_label="Devolución parcial", notes="Caso real DEV-000003",
            lines_input=[{"original_line_id": str(orig_line.id), "quantity": "1"}],
            return_to_inventory=True, item_condition="good", confirm_refund_now=False,
            refunds_input=[], simulate=True,
        )["pos_return"]
        note1 = ret1.electronic_note

        # Dejar la instancia REAL en estado persistido UNCERTAIN (sin response_summary StatusCode ni cude)
        ElectronicNote.objects.filter(pk=note1.pk).update(
            status=ElectronicNote.STATUS_UNCERTAIN, fiscal_number="", cude="", prefix="",
            quota_state=ElectronicNote.QUOTA_RESERVED, validated_at=None,
            last_error="No se encontró una resolución de facturación activa para los datos proporcionados",
        )
        ElectronicNoteEmissionAttempt.objects.filter(note=note1).update(
            status=ElectronicNoteEmissionAttempt.STATUS_UNCERTAIN,
            simulated=False,
            cude="",
            zip_key="",
            matias_uuid="",
            response_summary={},
            message="No se encontró una resolución de facturación activa para los datos proporcionados",
        )
        PosReturn.objects.filter(pk=ret1.pk).update(
            fiscal_status=PosSale.FISCAL_UNCERTAIN, fiscal_number="", cude="",
            inventory_status=PosReturn.INV_PENDING, refund_status=PosReturn.REFUND_PENDING,
        )
        ReceivableAdjustment.objects.filter(source_key=f"note:{note1.id}").delete()
        acc = ReceivableAccount.objects.get(invoice_id=sale_mix.sales_invoice_id)
        recompute_account_balances(acc)

        client = APIClient()
        client.force_authenticate(user=self.owner)
        url = f"/api/pos/returns/{ret1.id}/fiscal-recover/"
        fake_conn = type("Conn", (), {"enabled": True, "encrypted_access_token": "tok"})()
        fake_link = type("Link", (), {"matias_client_uuid": "cli-qa-2d"})()

        # 1) Respuesta ambigua (503) -> permanece UNCERTAIN fail-closed sin AttributeError ni reemisión
        with patch("apps.invoicing.notes_emission._connection", return_value=(fake_conn, fake_link)), \
             patch("apps.invoicing.notes_emission.decrypt_secret", return_value="plain"), \
             patch("apps.dian.fiscal_engine.matias_request", return_value={
                 "ok": False, "status_code": 503, "data": {"message": "Temporal"}, "error": "Service Unavailable",
             }):
            resp_amb = client.post(url, {"company_id": str(self.company.id)}, format="json")
        self.assertEqual(resp_amb.status_code, 200)
        self.assertEqual(resp_amb.json()["pos_return"]["fiscal_status"], PosSale.FISCAL_UNCERTAIN)
        self.assertEqual(note1.emission_attempts.count(), 1)

        # 2) response_summary={"StatusCode": "98"} con cude persistido -> consulta /status/document/{cude} sin AttributeError
        ElectronicNote.objects.filter(pk=note1.pk).update(cude="track-cude-98")
        ElectronicNoteEmissionAttempt.objects.filter(note=note1).update(
            cude="track-cude-98", response_summary={"StatusCode": "98"},
        )
        called_endpoints = []

        def fake_req_98(_conn, ep, method="GET", **_kw):
            called_endpoints.append((method, ep))
            return {"ok": False, "status_code": 503, "data": {}, "error": "Pendiente DIAN"}

        with patch("apps.invoicing.notes_emission._connection", return_value=(fake_conn, fake_link)), \
             patch("apps.invoicing.notes_emission.decrypt_secret", return_value="plain"), \
             patch("apps.dian.fiscal_engine.matias_request", side_effect=fake_req_98):
            resp_98 = client.post(url, {"company_id": str(self.company.id)}, format="json")
        self.assertEqual(resp_98.status_code, 200)
        self.assertTrue(any("/status/document/track-cude-98" in ep for _m, ep in called_endpoints))
        self.assertEqual(resp_98.json()["pos_return"]["fiscal_status"], PosSale.FISCAL_UNCERTAIN)

        # 3) Ausencia confirmada en TODOS los UUID -> recupera el MISMO DEV-000003 con nuevo intento seguro (simulado)
        ElectronicNote.objects.filter(pk=note1.pk).update(cude="")
        ElectronicNoteEmissionAttempt.objects.filter(note=note1).update(cude="", response_summary={})
        with patch("apps.invoicing.notes_emission._connection", return_value=(fake_conn, fake_link)), \
             patch("apps.invoicing.notes_emission.decrypt_secret", return_value="plain"), \
             patch("apps.dian.fiscal_engine.matias_request", return_value={
                 "ok": True, "status_code": 200, "data": {"success": True, "dataRecord": None},
             }):
            resp_rec = client.post(url, {"company_id": str(self.company.id), "simulate": True}, format="json")
        self.assertEqual(resp_rec.status_code, 200)
        self.assertEqual(resp_rec.json()["pos_return"]["fiscal_status"], PosSale.FISCAL_ACCEPTED)
        self.assertEqual(resp_rec.json()["pos_return"]["id"], str(ret1.id))
        self.assertEqual(PosReturn.objects.filter(original_sale=sale_mix).count(), 1)
        self.assertEqual(ElectronicNote.objects.filter(source_invoice=sale_mix.sales_invoice).count(), 1)
        acc.refresh_from_db()
        self.assertEqual(acc.balance_due, Decimal("5000.00"))
        self.assertEqual(StockBalance.objects.get(variant=self.variant, location=self.loc).quantity, Decimal("49.000"))

        # 4) Si upstream ya la aceptó -> concilia SIN reemitir (nunca llama POST /auto-increment/credit-notes)
        ElectronicNote.objects.filter(pk=note1.pk).update(status=ElectronicNote.STATUS_UNCERTAIN, fiscal_number="", cude="")
        PosReturn.objects.filter(pk=ret1.pk).update(fiscal_status=PosSale.FISCAL_UNCERTAIN, fiscal_number="", cude="")
        ElectronicNoteEmissionAttempt.objects.filter(note=note1).order_by("-attempt_number").update(
            status=ElectronicNoteEmissionAttempt.STATUS_UNCERTAIN, simulated=False,
        )
        post_calls = []

        def fake_req_acc(_conn, ep, method="GET", **_kw):
            if method == "POST" and "auto-increment" in ep:
                post_calls.append(ep)
            return {
                "ok": True,
                "status_code": 200,
                "data": {
                    "dataRecord": {
                        "shipping_history": {
                            "uuid": "ship-uuid-ok",
                            "document_number": "NCFE2",
                            "XmlDocumentKey": "cude-accepted-remote",
                            "response": {"IsValid": "true", "StatusCode": "00", "StatusMessage": "Autorizada"},
                        }
                    }
                },
            }

        with patch("apps.invoicing.notes_emission._connection", return_value=(fake_conn, fake_link)), \
             patch("apps.invoicing.notes_emission.decrypt_secret", return_value="plain"), \
             patch("apps.dian.fiscal_engine.matias_request", side_effect=fake_req_acc):
            resp_acc = client.post(url, {"company_id": str(self.company.id)}, format="json")
        self.assertEqual(resp_acc.status_code, 200)
        self.assertEqual(resp_acc.json()["pos_return"]["fiscal_status"], PosSale.FISCAL_ACCEPTED)
        self.assertEqual(resp_acc.json()["pos_return"]["cude"], "cude-accepted-remote")
        self.assertEqual(post_calls, [])

    def test_get_note_catalogs_excludes_nd_ds_pos_and_untyped_rows_from_nc_fev(self):
        from unittest.mock import patch
        from apps.invoicing.notes import get_note_catalogs

        fake_conn = type("Conn", (), {"enabled": True, "encrypted_access_token": "tok"})()
        fake_link = type("Link", (), {"matias_client_uuid": "cli-123"})()
        with patch("apps.invoicing.notes._connection", return_value=(fake_conn, fake_link)), \
             patch("apps.invoicing.notes.decrypt_secret", return_value="plain"), \
             patch("apps.invoicing.notes.matias_request", return_value={
                 "ok": True,
                 "data": {"dataRecords": {"data": [
                     {"id": 1, "code": "1", "name": "Intereses por mora"},  # sin type_document_id -> excluir
                     {"id": 2, "code": "1", "name": "Intereses", "type_document_id": 4},  # ND -> excluir de NC
                     {"id": 3, "code": "2", "name": "Gastos por cobrar", "type_document_id": 4},  # ND -> excluir de NC
                     {"id": 4, "code": "1", "name": "Ajuste documento soporte", "type_document_id": 15},  # DS -> excluir
                     {"id": 5, "code": "1", "name": "Devolución POS", "type_document_id": 94},  # POS -> excluir de FEV
                     {"id": 6, "code": "1", "name": "Devolución parcial de bienes", "type_document_id": 5},
                     {"id": 7, "code": "2", "name": "Anulación de factura electrónica", "type_document_id": 5},
                     {"id": 8, "code": "3", "name": "Cambio del valor", "type_document_id": 5},  # término ND -> excluir
                 ]}},
             }):
            cats = get_note_catalogs(self.company)
        credit_names = [i["name"].lower() for i in cats["credit_reasons"]]
        self.assertEqual(len(cats["credit_reasons"]), 2)
        self.assertTrue(all("interes" not in n for n in credit_names))
        self.assertTrue(all("gastos por cobrar" not in n for n in credit_names))
        self.assertTrue(all("documento soporte" not in n for n in credit_names))
        self.assertTrue(all("pos" not in n for n in credit_names))
        self.assertTrue(all("cambio del valor" not in n for n in credit_names))


