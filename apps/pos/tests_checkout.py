from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.billing.models import SubscriptionModuleBalance
from apps.companies.models import Company, CompanyProviderLink
from apps.dian.models import MatiasConnection
from apps.plans.models import Plan
from apps.inventory.models import (
    InventoryUnit,
    Product,
    ProductTax,
    ProductVariant,
    StockBalance,
    StockMovement,
    StorageLocation,
    Warehouse,
)
from apps.invoicing.models import SalesInvoice, StockReservation
from apps.pos.checkout_services import (
    build_pos_document_payload,
    confirm_pos_checkout,
    ensure_default_pos_payment_methods,
    retry_or_reconcile_pos_fiscal,
)
from apps.pos.models import (
    PosConfig,
    PosEstablishment,
    PosFiscalEmissionAttempt,
    PosPaymentMethod,
    PosRegister,
    PosSale,
    PosSalePayment,
    PosShift,
)
from apps.pos.services import PosError, close_pos_shift, open_pos_shift
from apps.pos.tasks import recover_abandoned_pos_attempts
from apps.subscriptions.models import Subscription
from apps.tenants.models import Tenant, TenantUser

User = get_user_model()


class PosCheckoutAndFiscalTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email="chk-owner@nuvvi.local", password="Password123!")
        self.other_user = User.objects.create_user(email="chk-other@nuvvi.local", password="Password123!")

        self.tenant = Tenant.objects.create(name="Tenant Checkout", status=Tenant.Status.ACTIVE)
        TenantUser.objects.create(tenant=self.tenant, user=self.owner, role=TenantUser.Role.OWNER, is_active=True)
        self.company = Company.objects.create(
            tenant=self.tenant,
            owner_user=self.owner,
            legal_name="COMERCIAL QA POS SAS",
            nit="900830830",
            email="chk@nuvvi.local",
            address="Cra 7 # 71-21",
            environment="sandbox",
        )

        self.other_tenant = Tenant.objects.create(name="Other Checkout", status=Tenant.Status.ACTIVE)
        TenantUser.objects.create(tenant=self.other_tenant, user=self.other_user, role=TenantUser.Role.OWNER, is_active=True)
        self.other_company = Company.objects.create(
            tenant=self.other_tenant,
            owner_user=self.other_user,
            legal_name="OTRA EMPRESA SAS",
            nit="900840840",
            email="other-chk@nuvvi.local",
            environment="sandbox",
        )

        now = timezone.now()
        self.plan = Plan.objects.create(code="QA-POS", name="Plan QA POS")
        self.sub = Subscription.objects.create(
            tenant=self.tenant,
            plan=self.plan,
            status=Subscription.Status.ACTIVE,
            current_period_start=now - timezone.timedelta(days=1),
            current_period_end=now + timezone.timedelta(days=30),
        )
        self.balance = SubscriptionModuleBalance.objects.create(
            subscription=self.sub,
            tenant=self.tenant,
            company=self.company,
            company_nit_snapshot=self.company.nit,
            module=SubscriptionModuleBalance.Module.INVOICING,
            quota=50,
            consumed_documents=0,
            committed_documents=0,
            period_starts_at=now - timezone.timedelta(days=1),
            period_ends_at=now + timezone.timedelta(days=30),
            status=SubscriptionModuleBalance.Status.ACTIVE,
        )

        self.wh = Warehouse.objects.create(company=self.company, name="Principal", code="P1")
        self.loc = StorageLocation.objects.create(company=self.company, warehouse=self.wh, name="Piso", code="L1")
        self.est = PosEstablishment.objects.create(
            company=self.company,
            environment="sandbox",
            name="Sede Centro",
            code="SC1",
            address="Calle 10 # 5-20",
            warehouse=self.wh,
            default_location=self.loc,
        )
        self.reg = PosRegister.objects.create(
            company=self.company,
            environment="sandbox",
            establishment=self.est,
            location=self.loc,
            name="Caja Principal",
            terminal_number="CJ01",
            sales_code_prefix="POS",
            prefix="FPOS",
            resolution_number="18760000001",
        )
        self.shift = open_pos_shift(
            company=self.company,
            register_id=self.reg.id,
            cashier=self.owner,
            opening_cash_amount=Decimal("100000.00"),
        )

        self.unit = InventoryUnit.objects.create(
            company=self.company, name="Unidad", code="94", matias_unit_id="70", quantity_precision=0
        )
        self.prod = Product.objects.create(
            company=self.company,
            name="Producto POS 100k",
            unit=self.unit,
            tax_behavior=Product.TAX_TAXED,
        )
        ProductTax.objects.create(
            company=self.company, product=self.prod, tax_id="1", code="01", name="IVA 19%", rate=Decimal("19.0000")
        )
        # 84033.61 * 1.19 ~= 100000.00 -> use 100000 tax-inclusive so total is exact $100.000
        self.var = ProductVariant.objects.create(
            company=self.company,
            product=self.prod,
            sku="POS-100K",
            barcode="7700000000100",
            base_price=Decimal("100000.0000"),
            final_price=Decimal("100000.0000"),
            price_includes_tax=True,
            is_default=True,
        )
        StockBalance.objects.create(company=self.company, variant=self.var, location=self.loc, quantity=Decimal("10.000"))

        self.methods = {m.code: m for m in ensure_default_pos_payment_methods(self.company)}

    def _cart_payload(self, qty="1"):
        return {
            "register_id": str(self.reg.id),
            "customer_name": "Consumidor final",
            "customer_dni": "222222222222",
            "document_mode": "pos_equivalent",
            "lines": [
                {
                    "product_id": self.prod.id,
                    "variant_id": self.var.id,
                    "quantity": qty,
                    "unit_price": "100000.0000",
                    "price_includes_tax": True,
                }
            ],
        }

    def test_exact_cash_change_combined_and_electronic_payments(self):
        # 1) Pago exacto en efectivo ($100.000)
        r1 = confirm_pos_checkout(
            company=self.company,
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "100000.00"}],
            document_mode="pos_equivalent",
            cart_payload=self._cart_payload("1"),
            simulate=True,
            simulation_scenario="success",
        )
        sale1 = r1["sale"]
        self.assertEqual(sale1.total, Decimal("100000.00"))
        self.assertEqual(sale1.paid_total, Decimal("100000.00"))
        self.assertEqual(sale1.change_total, Decimal("0.00"))
        self.assertEqual(sale1.fiscal_status, PosSale.FISCAL_ACCEPTED)
        self.assertEqual(sale1.inventory_status, PosSale.INVENTORY_DEDUCTED)
        self.shift.refresh_from_db()
        self.assertEqual(self.shift.expected_cash_amount, Decimal("200000.00"))

        # 2) Pago con cambio ($150.000 recibido -> $50.000 cambio; solo suma $100.000 al cajón)
        r2 = confirm_pos_checkout(
            company=self.company,
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "150000.00"}],
            document_mode="pos_equivalent",
            cart_payload=self._cart_payload("1"),
            simulate=True,
            simulation_scenario="success",
        )
        self.assertEqual(r2["sale"].change_total, Decimal("50000.00"))
        self.shift.refresh_from_db()
        self.assertEqual(self.shift.expected_cash_amount, Decimal("300000.00"))

        # 3) Pago combinado ($60.000 Transferencia + $50.000 Efectivo -> $40.000 efectivo neto + $10.000 cambio)
        r3 = confirm_pos_checkout(
            company=self.company,
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            payments_input=[
                {"payment_method_id": str(self.methods["TRANSFER"].id), "received_amount": "60000.00", "reference": "TRX-991"},
                {"payment_method_id": str(self.methods["CASH"].id), "received_amount": "50000.00"},
            ],
            document_mode="pos_equivalent",
            cart_payload=self._cart_payload("1"),
            simulate=True,
            simulation_scenario="success",
        )
        self.assertEqual(r3["sale"].change_total, Decimal("10000.00"))
        self.shift.refresh_from_db()
        self.assertEqual(self.shift.expected_cash_amount, Decimal("340000.00"))

        # 4) Pago electrónico puro (Nequi) no toca efectivo esperado
        r4 = confirm_pos_checkout(
            company=self.company,
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            payments_input=[
                {"payment_method_id": str(self.methods["NEQUI"].id), "received_amount": "100000.00", "reference": "NEQ-123"},
            ],
            document_mode="pos_equivalent",
            cart_payload=self._cart_payload("1"),
            simulate=True,
            simulation_scenario="success",
        )
        self.assertEqual(r4["sale"].fiscal_status, PosSale.FISCAL_ACCEPTED)
        self.shift.refresh_from_db()
        self.assertEqual(self.shift.expected_cash_amount, Decimal("340000.00"))

        # 5) Consumo de cupo e inventario exacto (4 ventas de 1 unidad)
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.consumed_documents, 4)
        self.assertEqual(self.balance.committed_documents, 0)
        sb = StockBalance.objects.get(variant=self.var, location=self.loc)
        self.assertEqual(sb.quantity, Decimal("6.000"))

    def test_insufficient_payment_double_click_closed_shift_and_stock_blocking(self):
        # Pago insuficiente
        with self.assertRaises(PosError) as ctx:
            confirm_pos_checkout(
                company=self.company,
                register_id=str(self.reg.id),
                user=self.owner,
                idempotency_key=str(uuid.uuid4()),
                payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "50000.00"}],
                document_mode="pos_equivalent",
                cart_payload=self._cart_payload("1"),
                simulate=True,
            )
        self.assertEqual(ctx.exception.code, "insufficient_payment")

        # Doble clic con misma idempotency_key
        idem = str(uuid.uuid4())
        first = confirm_pos_checkout(
            company=self.company,
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=idem,
            payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "100000.00"}],
            document_mode="pos_equivalent",
            cart_payload=self._cart_payload("1"),
            simulate=True,
        )
        second = confirm_pos_checkout(
            company=self.company,
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=idem,
            payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "100000.00"}],
            document_mode="pos_equivalent",
            cart_payload=self._cart_payload("1"),
            simulate=True,
        )
        self.assertFalse(first["idempotent_replay"])
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(first["sale"].id, second["sale"].id)
        self.assertEqual(PosSalePayment.objects.filter(sale=first["sale"]).count(), 1)
        self.assertEqual(StockMovement.objects.filter(company=self.company, movement_type=StockMovement.OUT).count(), 1)

        # Stock insuficiente (quedan 9, pide 12)
        with self.assertRaises(PosError) as ctx_stock:
            confirm_pos_checkout(
                company=self.company,
                register_id=str(self.reg.id),
                user=self.owner,
                idempotency_key=str(uuid.uuid4()),
                payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "1200000.00"}],
                document_mode="pos_equivalent",
                cart_payload=self._cart_payload("12"),
                simulate=True,
            )
        self.assertIn(ctx_stock.exception.code, ("insufficient_stock", "stock_insufficient"))

        # Venta con turno cerrado
        close_pos_shift(company=self.company, shift_id=self.shift.id, counted_cash_amount=Decimal("200000.00"), actor=self.owner)
        with self.assertRaises(PosError) as ctx_shift:
            confirm_pos_checkout(
                company=self.company,
                register_id=str(self.reg.id),
                user=self.owner,
                idempotency_key=str(uuid.uuid4()),
                payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "200000.00"}],
                document_mode="pos_equivalent",
                cart_payload=self._cart_payload("1"),
                simulate=True,
            )
        self.assertIn(ctx_shift.exception.code, ("shift_required", "shift_closed"))

    def test_fev_from_pos_avoids_double_stock_and_double_quota(self):
        # Simular emission_enabled_for / matias_request for FEV via SalesInvoice
        with patch("apps.invoicing.emission.emission_enabled_for", return_value=True), patch(
            "apps.invoicing.emission._connection"
        ) as mock_conn, patch("apps.invoicing.emission.decrypt_secret", return_value="tok"), patch(
            "apps.invoicing.emission.matias_request"
        ) as mock_req:
            mock_conn.return_value = (
                MatiasConnection(environment="sandbox"),
                CompanyProviderLink(company=self.company, matias_client_uuid="client-123"),
            )
            mock_req.return_value = {
                "ok": True,
                "status_code": 200,
                "data": {
                    "uuid": str(uuid.uuid4()),
                    "document_number": "FEV101",
                    "XmlDocumentKey": "cufe123456",
                    "response": {"IsValid": "true", "StatusCode": "00", "StatusMessage": "Autorizada"},
                },
            }
            res = confirm_pos_checkout(
                company=self.company,
                register_id=str(self.reg.id),
                user=self.owner,
                idempotency_key=str(uuid.uuid4()),
                payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "200000.00"}],
                document_mode="fev",
                cart_payload=self._cart_payload("2"),
            )

        sale = res["sale"]
        self.assertIsNotNone(sale.sales_invoice_id)
        self.assertEqual(sale.fiscal_status, PosSale.FISCAL_ACCEPTED)
        self.assertEqual(sale.inventory_status, PosSale.INVENTORY_DEDUCTED)
        # Solo 1 factura y 1 movimiento de salida (sin doble descuento!)
        self.assertEqual(SalesInvoice.objects.filter(company=self.company).count(), 1)
        self.assertEqual(StockMovement.objects.filter(company=self.company, movement_type=StockMovement.OUT).count(), 1)
        sb = StockBalance.objects.get(variant=self.var, location=self.loc)
        self.assertEqual(sb.quantity, Decimal("8.000"))
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.consumed_documents, 1)

    def test_matias_pos_payload_rejection_timeout_recovery_and_worker_restart(self):
        # 1) Rechazo fiscal después de cobrar: dinero y reserva permanecen intactos
        res_rej = confirm_pos_checkout(
            company=self.company,
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "100000.00"}],
            document_mode="pos_equivalent",
            cart_payload=self._cart_payload("1"),
            simulate=True,
            simulation_scenario="rejected",
        )
        sale_rej = res_rej["sale"]
        self.assertEqual(sale_rej.payment_status, PosSale.PAYMENT_PAID)
        self.assertEqual(sale_rej.fiscal_status, PosSale.FISCAL_REJECTED)
        self.assertEqual(sale_rej.inventory_status, PosSale.INVENTORY_RESERVED)
        self.shift.refresh_from_db()
        self.assertEqual(self.shift.expected_cash_amount, Decimal("200000.00"))
        self.assertEqual(StockReservation.objects.filter(pos_sale=sale_rej, status=StockReservation.STATUS_ACTIVE).count(), 1)

        # Verificar payload oficial MATIAS type_document_id=20
        payload = build_pos_document_payload(sale_rej, pos_config=self.company.pos_configs.first())
        self.assertEqual(payload["type_document_id"], 20)
        self.assertEqual(payload["graphic_representation"], 0)
        self.assertEqual(payload["send_email"], 0)
        self.assertEqual(payload["point_of_sale"]["terminal_number"], "CJ01")
        self.assertIn("software_manufacturer", payload)

        # Recuperar después del rechazo
        recovered_rej = retry_or_reconcile_pos_fiscal(
            company=self.company, sale_id=str(sale_rej.id), user=self.owner, simulate=True, simulation_scenario="success"
        )
        self.assertEqual(recovered_rej.fiscal_status, PosSale.FISCAL_ACCEPTED)
        self.assertEqual(recovered_rej.inventory_status, PosSale.INVENTORY_DEDUCTED)

        # 2) Timeout durante emisión -> uncertain -> conciliación posterior
        res_to = confirm_pos_checkout(
            company=self.company,
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "100000.00"}],
            document_mode="pos_equivalent",
            cart_payload=self._cart_payload("1"),
            simulate=True,
            simulation_scenario="timeout",
        )
        sale_to = res_to["sale"]
        self.assertEqual(sale_to.fiscal_status, PosSale.FISCAL_UNCERTAIN)
        self.assertEqual(StockReservation.objects.filter(pos_sale=sale_to, status=StockReservation.STATUS_ACTIVE).count(), 1)

        reconciled = retry_or_reconcile_pos_fiscal(
            company=self.company, sale_id=str(sale_to.id), user=self.owner, simulate=True, simulation_scenario="success"
        )
        self.assertEqual(reconciled.fiscal_status, PosSale.FISCAL_ACCEPTED)
        self.assertEqual(reconciled.inventory_status, PosSale.INVENTORY_DEDUCTED)

        # 3) Reinicio de worker: intento stale en sending pasa a uncertain
        stale_att = PosFiscalEmissionAttempt.objects.create(
            company=self.company,
            environment="sandbox",
            sale=sale_to,
            document_mode="pos_equivalent",
            attempt_number=99,
            document_uuid=sale_to.document_uuid,
            status=PosFiscalEmissionAttempt.STATUS_SENDING,
        )
        PosFiscalEmissionAttempt.objects.filter(pk=stale_att.pk).update(
            updated_at=timezone.now() - timezone.timedelta(minutes=10)
        )
        rec_stats = recover_abandoned_pos_attempts()
        self.assertEqual(rec_stats["pos_stale_sending"], 1)
        stale_att.refresh_from_db()
        self.assertEqual(stale_att.status, PosFiscalEmissionAttempt.STATUS_UNCERTAIN)

        # 4) Aislamiento entre empresas vía API
        client = APIClient()
        client.force_authenticate(user=self.other_user)
        resp_hist = client.get("/api/pos/sales/history/")
        self.assertEqual(resp_hist.status_code, 200)
        self.assertEqual(resp_hist.json()["count"], 0)
        resp_rec = client.post(f"/api/pos/sales/{sale_to.id}/fiscal-recover/", {})
        self.assertEqual(resp_rec.status_code, 404)

    def test_pos_rejection_releases_committed_quota_and_linked_fev_totals_match(self):
        from apps.billing.models import SubscriptionModuleBalance
        from apps.invoicing.fiscal import _validate_totals
        from apps.invoicing.models import SalesInvoice

        balance = SubscriptionModuleBalance.objects.get(subscription=self.sub, company=self.company)
        balance.committed_documents = 0
        balance.consumed_documents = 0
        balance.quota = 10
        balance.save(update_fields=["committed_documents", "consumed_documents", "quota"])

        res_rej = confirm_pos_checkout(
            company=self.company,
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "100000.00"}],
            document_mode="pos_equivalent",
            cart_payload=self._cart_payload("1"),
            simulate=True,
            simulation_scenario="rejected",
        )
        sale_rej = res_rej["sale"]
        balance.refresh_from_db()
        self.assertEqual(sale_rej.fiscal_status, PosSale.FISCAL_REJECTED)
        self.assertEqual(sale_rej.quota_state, "released")
        self.assertEqual(balance.committed_documents, 0)

        res_fev = confirm_pos_checkout(
            company=self.company,
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "100000.00"}],
            document_mode="fev",
            cart_payload=self._cart_payload("1"),
            simulate=True,
            simulation_scenario="rejected",
        )
        sale_fev = res_fev["sale"]
        inv = SalesInvoice.objects.prefetch_related("lines__taxes").get(pk=sale_fev.sales_invoice_id)
        self.assertTrue(all(not line.price_includes_tax for line in inv.lines.all()))
        _validate_totals(inv)

    def test_fau02_untaxed_and_mixed_pos_tax_exclusive_amount_and_patch_recovery(self):
        # Producto sin impuestos (similar a QA CUADERNO PRUEBA x 2 = $20.000)
        prod_no_tax = Product.objects.create(
            company=self.company, name="QA CUADERNO PRUEBA", unit=self.unit, tax_behavior=Product.TAX_EXCLUDED
        )
        var_no_tax = ProductVariant.objects.create(
            company=self.company,
            product=prod_no_tax,
            sku="CUA-01",
            base_price=Decimal("10000.0000"),
            final_price=Decimal("10000.0000"),
            price_includes_tax=False,
            is_default=True,
        )
        StockBalance.objects.create(company=self.company, variant=var_no_tax, location=self.loc, quantity=Decimal("13.000"))

        self.shift.refresh_from_db()
        cash_before = self.shift.expected_cash_amount
        balance_before = SubscriptionModuleBalance.objects.get(subscription=self.sub, company=self.company)
        consumed_before = balance_before.consumed_documents
        committed_before = balance_before.committed_documents

        # Venta rechazada como DPOS5 (UUID remoto ya creado por MATIAS)
        dpos5_uuid = "c6ddec16-03b7-11f2-a6fe-d843ae899220"
        res_rej = confirm_pos_checkout(
            company=self.company,
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "20000.00"}],
            document_mode="pos_equivalent",
            cart_payload={
                "register_id": str(self.reg.id),
                "customer_name": "Consumidor final",
                "customer_dni": "222222222222",
                "document_mode": "pos_equivalent",
                "lines": [
                    {
                        "product_id": prod_no_tax.id,
                        "variant_id": var_no_tax.id,
                        "quantity": "2",
                        "unit_price": "10000.0000",
                        "price_includes_tax": False,
                    }
                ],
            },
            simulate=True,
            simulation_scenario="rejected",
        )
        sale = res_rej["sale"]
        att1 = sale.fiscal_attempts.first()
        PosFiscalEmissionAttempt.objects.filter(pk=att1.pk).update(matias_uuid=dpos5_uuid)
        original_doc_uuid = sale.document_uuid

        cfg = self.company.pos_configs.first()
        payload_untaxed = build_pos_document_payload(sale, pos_config=cfg)
        self.assertEqual(payload_untaxed["currency_id"], 272)
        self.assertEqual(payload_untaxed["legal_monetary_totals"]["line_extension_amount"], "20000.00")
        self.assertEqual(payload_untaxed["legal_monetary_totals"]["tax_exclusive_amount"], "0.00")
        self.assertEqual(payload_untaxed["legal_monetary_totals"]["tax_inclusive_amount"], "20000.00")
        self.assertEqual(payload_untaxed["legal_monetary_totals"]["payable_amount"], 20000.0)
        self.assertNotIn("tax_totals", payload_untaxed)

        # Recuperación idempotente: PATCH al UUID existente sin duplicar venta, cobro ni stock
        fake_conn = MatiasConnection(environment="sandbox", enabled=True, base_url="https://sandbox.example", encrypted_access_token="enc")
        fake_link = CompanyProviderLink(company=self.company, matias_client_uuid="cli-pos", environment="sandbox")
        with patch("apps.invoicing.emission.emission_enabled_for", return_value=True), patch(
            "apps.invoicing.emission._connection", return_value=(fake_conn, fake_link)
        ), patch("apps.pos.checkout_services.decrypt_secret", return_value="tok"), patch(
            "apps.pos.checkout_services.matias_request",
            return_value={
                "ok": True,
                "status_code": 200,
                "data": {
                    "uuid": dpos5_uuid,
                    "document_number": "DPOS5",
                    "XmlDocumentKey": "cude-dpos5-ok",
                    "response": {"IsValid": "true", "StatusCode": "00", "StatusMessage": "Autorizada"},
                },
            },
        ) as mock_req:
            recovered = retry_or_reconcile_pos_fiscal(company=self.company, sale_id=str(sale.id), user=self.owner)

        self.assertEqual(recovered.fiscal_status, PosSale.FISCAL_ACCEPTED)
        self.assertEqual(recovered.fiscal_number, "DPOS5")
        self.assertEqual(recovered.document_uuid, original_doc_uuid)
        self.assertEqual(mock_req.call_args.kwargs["method"], "PATCH")
        self.assertIn(f"/auto-increment/pos-documents/{dpos5_uuid}", mock_req.call_args.args[1])
        self.assertEqual(mock_req.call_args.kwargs["payload"]["legal_monetary_totals"]["tax_exclusive_amount"], "0.00")

        # Sin duplicación de cobro, caja, movimiento de inventario ni cuota
        self.shift.refresh_from_db()
        self.assertEqual(self.shift.expected_cash_amount, cash_before + Decimal("20000.00"))
        self.assertEqual(PosSalePayment.objects.filter(sale=sale).count(), 1)
        self.assertEqual(StockMovement.objects.filter(company=self.company, movement_type=StockMovement.OUT).count(), 1)
        self.assertEqual(StockBalance.objects.get(variant=var_no_tax, location=self.loc).quantity, Decimal("11.000"))
        balance_after = SubscriptionModuleBalance.objects.get(subscription=self.sub, company=self.company)
        self.assertEqual(balance_after.consumed_documents, consumed_before + 1)
        self.assertEqual(balance_after.committed_documents, committed_before)

        # Venta mixta (sin impuesto + doble impuesto en una sola línea): cuenta base gravada una sola vez
        prod_multi = Product.objects.create(company=self.company, name="Bebida Gravada", unit=self.unit, tax_behavior=Product.TAX_TAXED)
        ProductTax.objects.create(company=self.company, product=prod_multi, tax_id="1", code="01", name="IVA 19%", rate=Decimal("19.0000"))
        ProductTax.objects.create(company=self.company, product=prod_multi, tax_id="4", code="04", name="INC 8%", rate=Decimal("8.0000"))
        var_multi = ProductVariant.objects.create(
            company=self.company,
            product=prod_multi,
            sku="BEB-01",
            base_price=Decimal("10000.0000"),
            final_price=Decimal("10000.0000"),
            price_includes_tax=False,
            is_default=True,
        )
        StockBalance.objects.create(company=self.company, variant=var_multi, location=self.loc, quantity=Decimal("10.000"))
        res_mixed = confirm_pos_checkout(
            company=self.company,
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": "22700.00"}],
            document_mode="pos_equivalent",
            cart_payload={
                "register_id": str(self.reg.id),
                "customer_name": "Consumidor final",
                "customer_dni": "222222222222",
                "document_mode": "pos_equivalent",
                "lines": [
                    {
                        "product_id": prod_no_tax.id,
                        "variant_id": var_no_tax.id,
                        "quantity": "1",
                        "unit_price": "10000.0000",
                        "price_includes_tax": False,
                    },
                    {
                        "product_id": prod_multi.id,
                        "variant_id": var_multi.id,
                        "quantity": "1",
                        "unit_price": "10000.0000",
                        "price_includes_tax": False,
                    },
                ],
            },
            simulate=True,
            simulation_scenario="rejected",
        )
        payload_mixed = build_pos_document_payload(res_mixed["sale"], pos_config=cfg)
        self.assertEqual(payload_mixed["legal_monetary_totals"]["line_extension_amount"], "20000.00")
        self.assertEqual(payload_mixed["legal_monetary_totals"]["tax_exclusive_amount"], "10000.00")
        self.assertEqual(payload_mixed["legal_monetary_totals"]["tax_inclusive_amount"], "22700.00")

        # Conciliación de venta UNCERTAIN leyendo directamente la salida de query_matias_status
        with patch("apps.invoicing.emission._connection", return_value=(fake_conn, fake_link)), patch(
            "apps.pos.checkout_services.decrypt_secret", return_value="tok"
        ), patch(
            "apps.pos.checkout_services.query_matias_status",
            return_value={
                "response": {"ok": True, "status_code": 200, "data": {}},
                "classification": "accepted",
                "code": "00",
                "extracted": {
                    "raw": {"XmlDocumentKey": "cude-reconciled"},
                    "fiscal": {"StatusCode": "00", "StatusMessage": "Validada"},
                    "cufe": "cude-reconciled",
                    "fiscal_number": "DPOS6",
                },
            },
        ), patch("apps.pos.checkout_services.matias_request") as mock_no_post:
            PosFiscalEmissionAttempt.objects.filter(sale=res_mixed["sale"]).update(simulated=False)
            PosSale.objects.filter(id=res_mixed["sale"].id).update(fiscal_status=PosSale.FISCAL_UNCERTAIN)
            reconciled = retry_or_reconcile_pos_fiscal(company=self.company, sale_id=str(res_mixed["sale"].id), user=self.owner)
        self.assertEqual(reconciled.fiscal_status, PosSale.FISCAL_ACCEPTED)
        self.assertEqual(reconciled.fiscal_number, "DPOS6")
        self.assertEqual(reconciled.cude, "cude-reconciled")
        mock_no_post.assert_not_called()

    def test_real_buyer_snapshot_and_pos_customer_catalog_ids(self):
        from apps.contacts.models import CommercialContact
        from apps.pos.sales_services import save_or_suspend_pos_sale

        buyer = CommercialContact.objects.create(
            tenant=self.tenant,
            contact_type=CommercialContact.TYPE_CUSTOMER,
            identity_document_id="3",
            identity_document_code="NIT",
            dni="9999999811",
            company_name="QA COMPRADOR UNO",
            type_organization_id=2,
            email="comprador.qa@nuvvi.local",
            mobile="+573001234567",
            country_id="45",
            department_id="21",
            city_id="687",
            address="Calle 1 # 2-3",
            postal_code="500001",
            tax_regime_id="2",
            tax_level_id="5",
        )
        saved = save_or_suspend_pos_sale(
            company=self.company,
            register_id=str(self.reg.id),
            user=self.owner,
            data={
                "register_id": str(self.reg.id),
                "customer_id": str(buyer.id),
                "document_mode": "pos_equivalent",
                "lines": [
                    {
                        "product_id": self.prod.id,
                        "variant_id": self.var.id,
                        "quantity": "1",
                        "unit_price": "100000.0000",
                        "price_includes_tax": True,
                    }
                ],
            },
        )
        self.assertEqual(saved.customer_snapshot["identity_document_id"], "3")
        self.assertEqual(saved.customer_snapshot["city_id"], "687")
        self.assertEqual(saved.customer_snapshot["country_id"], "45")
        self.assertEqual(saved.customer_snapshot["tax_regime_id"], 2)
        self.assertEqual(saved.customer_snapshot["tax_level_id"], "5")

        cfg = self.company.pos_configs.first() or PosConfig.objects.create(company=self.company, environment="sandbox")
        payload = build_pos_document_payload(saved, pos_config=cfg)
        self.assertEqual(payload["customer"]["dni"], "9999999811")
        self.assertEqual(payload["customer"]["company_name"], "QA COMPRADOR UNO")
        self.assertEqual(payload["customer"]["identity_document_id"], "3")
        self.assertEqual(payload["customer"]["type_organization_id"], 2)
        self.assertEqual(payload["customer"]["tax_regime_id"], 2)
        self.assertEqual(payload["customer"]["tax_level_id"], "5")
        self.assertEqual(payload["customer"]["country_id"], "45")
        self.assertEqual(payload["customer"]["city_id"], "687")
        self.assertEqual(payload["customer"]["address"], "Calle 1 # 2-3")
        self.assertEqual(payload["customer"]["mobile"], "3001234567")

        # Venta histórica con customer_snapshot={} recupera IDs reales desde sale.customer
        PosSale.objects.filter(id=saved.id).update(customer_snapshot={})
        saved.refresh_from_db()
        rebuilt = build_pos_document_payload(saved, pos_config=cfg)
        self.assertEqual(rebuilt["customer"]["identity_document_id"], "3")
        self.assertEqual(rebuilt["customer"]["city_id"], "687")
        self.assertEqual(rebuilt["customer"]["tax_level_id"], "5")
