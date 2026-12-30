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
