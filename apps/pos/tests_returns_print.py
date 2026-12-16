from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.billing.models import SubscriptionModuleBalance
from apps.companies.models import Company, CompanyProviderLink
from apps.dian.models import MatiasConnection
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
from apps.plans.models import Plan
from apps.pos.checkout_services import confirm_pos_checkout, ensure_default_pos_payment_methods
from apps.pos.models import (
    PosConfig,
    PosEstablishment,
    PosRegister,
    PosReturn,
    PosSale,
)
from apps.pos.print_services import build_pos_sale_receipt_html, render_pos_receipt_pdf
from apps.pos.returns_services import (
    build_pos_note_payload,
    confirm_pos_return,
    retry_or_reconcile_pos_return_fiscal,
)
from apps.pos.services import PosError, close_pos_shift, open_pos_shift
from apps.radian.models import RadianDocument, RadianEvent
from apps.subscriptions.models import Subscription
from apps.tenants.models import Tenant, TenantUser

User = get_user_model()


class PosReturnsAndPrintTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email="ret-owner@nuvvi.local", password="Password123!")
        self.other_user = User.objects.create_user(email="ret-other@nuvvi.local", password="Password123!")

        self.tenant = Tenant.objects.create(name="Tenant Returns", status=Tenant.Status.ACTIVE)
        TenantUser.objects.create(tenant=self.tenant, user=self.owner, role=TenantUser.Role.OWNER, is_active=True)
        self.company = Company.objects.create(
            tenant=self.tenant,
            owner_user=self.owner,
            legal_name="COMERCIAL DEVOLUCIONES SAS",
            nit="900850850",
            email="ret@nuvvi.local",
            address="Av 1 # 2-3",
            environment="sandbox",
        )

        self.other_tenant = Tenant.objects.create(name="Other Ret", status=Tenant.Status.ACTIVE)
        TenantUser.objects.create(tenant=self.other_tenant, user=self.other_user, role=TenantUser.Role.OWNER, is_active=True)
        self.other_company = Company.objects.create(
            tenant=self.other_tenant,
            owner_user=self.other_user,
            legal_name="OTRA RET SAS",
            nit="900860860",
            email="other-ret@nuvvi.local",
            environment="sandbox",
        )

        now = timezone.now()
        self.plan = Plan.objects.create(code="QA-RET", name="Plan QA Returns")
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
        self.loc = StorageLocation.objects.create(company=self.company, warehouse=self.wh, name="Piso", code="L1", is_sellable=True)
        self.est = PosEstablishment.objects.create(
            company=self.company, environment="sandbox", name="Sede 1", code="S1", warehouse=self.wh, default_location=self.loc
        )
        self.reg = PosRegister.objects.create(
            company=self.company,
            environment="sandbox",
            establishment=self.est,
            location=self.loc,
            name="Caja 1",
            terminal_number="CJ01",
            sales_code_prefix="POS",
            prefix="FPOS",
            resolution_number="18760000001",
        )
        self.shift = open_pos_shift(
            company=self.company, register_id=self.reg.id, cashier=self.owner, opening_cash_amount=Decimal("200000.00")
        )

        self.unit = InventoryUnit.objects.create(
            company=self.company, name="Unidad", code="94", matias_unit_id="70", quantity_precision=0
        )
        self.prod = Product.objects.create(company=self.company, name="Camisa Polo", unit=self.unit, tax_behavior=Product.TAX_TAXED)
        ProductTax.objects.create(company=self.company, product=self.prod, tax_id="1", code="01", name="IVA 19%", rate=Decimal("19.0000"))
        self.var = ProductVariant.objects.create(
            company=self.company,
            product=self.prod,
            sku="CAM-01",
            barcode="7700000000500",
            base_price=Decimal("50000.0000"),
            final_price=Decimal("50000.0000"),
            price_includes_tax=True,
            is_default=True,
        )
        StockBalance.objects.create(company=self.company, variant=self.var, location=self.loc, quantity=Decimal("20.000"))
        self.methods = {m.code: m for m in ensure_default_pos_payment_methods(self.company)}

    def _make_confirmed_sale(self, qty="5", doc_mode="pos_equivalent"):
        total_val = Decimal(qty) * Decimal("50000.00")
        cart = {
            "register_id": str(self.reg.id),
            "customer_name": "Consumidor final",
            "customer_dni": "222222222222",
            "document_mode": doc_mode,
            "lines": [
                {
                    "product_id": self.prod.id,
                    "variant_id": self.var.id,
                    "quantity": qty,
                    "unit_price": "50000.0000",
                    "price_includes_tax": True,
                }
            ],
        }
        return confirm_pos_checkout(
            company=self.company,
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            payments_input=[{"payment_method_id": str(self.methods["CASH"].id), "received_amount": f"{total_val:.2f}"}],
            document_mode=doc_mode,
            cart_payload=cart,
            simulate=True,
            simulation_scenario="success",
        )["sale"]

    def test_partial_second_over_return_combined_refund_and_different_shift(self):
        sale = self._make_confirmed_sale(qty="5")
        # Venta suma 250.000 al turno inicial (200.000 + 250.000 = 450.000); stock queda en 15
        orig_line = sale.lines.first()

        # Cambiar precio de catálogo después de la venta: la devolución NO debe usar el precio nuevo
        self.var.final_price = Decimal("99000.0000")
        self.var.save()

        # 1) Primera devolución parcial: 2 unidades ($100.000) con reintegro combinado ($60.000 efectivo + $40.000 transferencia)
        r1 = confirm_pos_return(
            company=self.company,
            sale_id=str(sale.id),
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            operation_kind=PosReturn.OP_PARTIAL_RETURN,
            reason_code="1",
            reason_label="Devolución parcial",
            lines_input=[{"original_line_id": str(orig_line.id), "quantity": "2"}],
            return_to_inventory=True,
            item_condition=PosReturn.COND_GOOD,
            refunds_input=[
                {"payment_method_id": str(self.methods["CASH"].id), "amount": "60000.00"},
                {"payment_method_id": str(self.methods["TRANSFER"].id), "amount": "40000.00", "reference": "REF-100"},
            ],
            simulate=True,
        )
        ret1 = r1["pos_return"]
        self.assertEqual(ret1.total, Decimal("100000.00"))
        self.assertEqual(ret1.fiscal_status, PosSale.FISCAL_ACCEPTED)
        self.assertEqual(ret1.inventory_status, PosReturn.INV_RETURNED)
        self.shift.refresh_from_db()
        # Solo disminuyó el efectivo ($60.000), no la transferencia: 450.000 - 60.000 = 390.000
        self.assertEqual(self.shift.expected_cash_amount, Decimal("390000.00"))
        self.assertEqual(StockBalance.objects.get(variant=self.var, location=self.loc).quantity, Decimal("17.000"))

        # Verificar contrato oficial Nota Crédito POS (type_document_id: 94, scheme_name: CUDE-SHA384)
        payload_nc = build_pos_note_payload(ret1)
        self.assertEqual(payload_nc["type_document_id"], 94)
        self.assertEqual(payload_nc["operation_type_id"], 11)
        self.assertEqual(payload_nc["billing_reference"]["scheme_name"], "CUDE-SHA384")

        # 2) Intento de sobredevolución (quedan 3, pide 4)
        with self.assertRaises(PosError) as ctx_over:
            confirm_pos_return(
                company=self.company,
                sale_id=str(sale.id),
                register_id=str(self.reg.id),
                user=self.owner,
                idempotency_key=str(uuid.uuid4()),
                operation_kind=PosReturn.OP_PARTIAL_RETURN,
                lines_input=[{"original_line_id": str(orig_line.id), "quantity": "4"}],
                return_to_inventory=False,
                confirm_refund_now=False,
                simulate=True,
            )
        self.assertEqual(ctx_over.exception.code, "over_return_quantity")

        # 3) Cerrar turno 1 y abrir turno 2 con poco efectivo -> validar devolución en otro turno y caja sin efectivo
        close_pos_shift(company=self.company, shift_id=self.shift.id, counted_cash_amount=Decimal("390000.00"), actor=self.owner)
        shift2 = open_pos_shift(
            company=self.company, register_id=self.reg.id, cashier=self.owner, opening_cash_amount=Decimal("20000.00")
        )
        with self.assertRaises(PosError) as ctx_cash:
            confirm_pos_return(
                company=self.company,
                sale_id=str(sale.id),
                register_id=str(self.reg.id),
                user=self.owner,
                idempotency_key=str(uuid.uuid4()),
                operation_kind=PosReturn.OP_PARTIAL_RETURN,
                lines_input=[{"original_line_id": str(orig_line.id), "quantity": "1"}],
                return_to_inventory=True,
                refunds_input=[{"payment_method_id": str(self.methods["CASH"].id), "amount": "50000.00"}],
                simulate=True,
            )
        self.assertEqual(ctx_cash.exception.code, "insufficient_cash")

        # Segunda devolución válida usando transferencia en turno 2 (turno 1 histórico permanece intacto!)
        r2 = confirm_pos_return(
            company=self.company,
            sale_id=str(sale.id),
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            operation_kind=PosReturn.OP_PARTIAL_RETURN,
            lines_input=[{"original_line_id": str(orig_line.id), "quantity": "1"}],
            return_to_inventory=True,
            refunds_input=[{"payment_method_id": str(self.methods["TRANSFER"].id), "amount": "50000.00", "reference": "TRX-2"}],
            simulate=True,
        )
        self.assertEqual(r2["pos_return"].shift_id, shift2.id)
        self.assertEqual(r2["pos_return"].original_shift_id, self.shift.id)
        self.shift.refresh_from_db()
        self.assertEqual(self.shift.expected_cash_amount, Decimal("390000.00"))

    def test_discount_no_stock_damaged_location_debit_note_and_timeout_recovery(self):
        sale = self._make_confirmed_sale(qty="3")
        orig_line = sale.lines.first()

        # 1) Descuento posterior sin retorno físico
        r_disc = confirm_pos_return(
            company=self.company,
            sale_id=str(sale.id),
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            operation_kind=PosReturn.OP_DISCOUNT,
            lines_input=[{"original_line_id": str(orig_line.id), "quantity": "1", "amount": "10000.00"}],
            return_to_inventory=True,  # debe forzarse False por ser descuento
            confirm_refund_now=False,
            simulate=True,
        )
        self.assertFalse(r_disc["pos_return"].return_to_inventory)
        self.assertEqual(r_disc["pos_return"].inventory_status, PosReturn.INV_NONE)

        # 2) Producto dañado sin ubicación no vendible -> bloqueado
        with self.assertRaises(PosError) as ctx_dmg:
            confirm_pos_return(
                company=self.company,
                sale_id=str(sale.id),
                register_id=str(self.reg.id),
                user=self.owner,
                idempotency_key=str(uuid.uuid4()),
                operation_kind=PosReturn.OP_PARTIAL_RETURN,
                lines_input=[{"original_line_id": str(orig_line.id), "quantity": "1"}],
                return_to_inventory=True,
                item_condition=PosReturn.COND_DAMAGED,
                confirm_refund_now=False,
                simulate=True,
            )
        self.assertEqual(ctx_dmg.exception.code, "non_sellable_location_required")

        # Crear ubicación de cuarentena (is_sellable=False) y repetir con timeout + recuperación sin duplicar inventario
        quarantine = StorageLocation.objects.create(
            company=self.company, warehouse=self.wh, name="Cuarentena", code="Q1", is_sellable=False
        )
        r_to = confirm_pos_return(
            company=self.company,
            sale_id=str(sale.id),
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            operation_kind=PosReturn.OP_PARTIAL_RETURN,
            lines_input=[{"original_line_id": str(orig_line.id), "quantity": "1"}],
            return_to_inventory=True,
            item_condition=PosReturn.COND_DAMAGED,
            confirm_refund_now=False,
            simulate=True,
            simulation_scenario="timeout",
        )
        ret_to = r_to["pos_return"]
        self.assertEqual(ret_to.fiscal_status, PosSale.FISCAL_UNCERTAIN)
        self.assertEqual(ret_to.target_location_id, quarantine.id)
        self.assertEqual(ret_to.inventory_status, PosReturn.INV_PENDING)

        recovered = retry_or_reconcile_pos_return_fiscal(
            company=self.company, return_id=str(ret_to.id), user=self.owner, simulate=True, simulation_scenario="success"
        )
        self.assertEqual(recovered.fiscal_status, PosSale.FISCAL_ACCEPTED)
        self.assertEqual(recovered.inventory_status, PosReturn.INV_RETURNED)
        self.assertEqual(StockBalance.objects.get(variant=self.var, location=quarantine).quantity, Decimal("1.000"))

        # 3) Nota Débito POS (type_document_id: 93, operation_type_id: 14)
        r_nd = confirm_pos_return(
            company=self.company,
            sale_id=str(sale.id),
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            operation_kind=PosReturn.OP_DEBIT_INCREASE,
            reason_code="9",
            lines_input=[{"original_line_id": str(orig_line.id), "quantity": "1", "amount": "15000.00"}],
            return_to_inventory=False,
            confirm_refund_now=False,
            simulate=True,
        )
        payload_nd = build_pos_note_payload(r_nd["pos_return"])
        self.assertEqual(payload_nd["type_document_id"], 93)
        self.assertEqual(payload_nd["operation_type_id"], 14)

    def test_fev_return_radian_block_and_58mm_80mm_letter_pdf_printing(self):
        # Emitir FEV desde POS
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
                    "document_number": "FEV201",
                    "XmlDocumentKey": "cufe201abc",
                    "response": {"IsValid": "true", "StatusCode": "00", "StatusMessage": "Autorizada"},
                },
            }
            sale_fev = self._make_confirmed_sale(qty="1", doc_mode="fev")

        # Bloqueo RADIAN (evento 033 aceptado sobre la factura)
        rdoc = RadianDocument.objects.create(
            company=self.company,
            environment="sandbox",
            cufe_cude="cufe201abc",
            folio="FEV201",
            sales_invoice=sale_fev.sales_invoice,
            direction=RadianDocument.DIRECTION_ISSUED,
        )
        RadianEvent.objects.create(
            company=self.company,
            document=rdoc,
            event_code=RadianEvent.CODE_033,
            status=RadianEvent.STATUS_ACCEPTED,
        )
        with self.assertRaises(PosError) as ctx_rad:
            confirm_pos_return(
                company=self.company,
                sale_id=str(sale_fev.id),
                register_id=str(self.reg.id),
                user=self.owner,
                idempotency_key=str(uuid.uuid4()),
                operation_kind=PosReturn.OP_FULL_RETURN,
                confirm_refund_now=False,
                simulate=True,
            )
        self.assertEqual(ctx_rad.exception.code, "radian_accepted_note_blocked")

        # Impresión térmica 58mm, 80mm y Carta + comprobante pendiente sin QR ficticio
        sale_pos = self._make_confirmed_sale(qty="1", doc_mode="pos_equivalent")
        for fmt in (PosConfig.PAPER_58MM, PosConfig.PAPER_80MM, PosConfig.PAPER_LETTER):
            html = build_pos_sale_receipt_html(sale_pos, paper_size=fmt)
            self.assertIn("DOCUMENTO EQUIVALENTE ELECTRÓNICO P.O.S.", html)
            self.assertIn("<svg", html)
            pdf_bytes = render_pos_receipt_pdf(html, paper_size=fmt)
            self.assertTrue(pdf_bytes.startswith(b"%PDF"))

        # Venta pendiente de validación -> constancia comercial SIN QR fiscal
        sale_pos.fiscal_status = PosSale.FISCAL_UNCERTAIN
        sale_pos.save(update_fields=["fiscal_status"])
        html_pending = build_pos_sale_receipt_html(sale_pos, paper_size=PosConfig.PAPER_80MM)
        self.assertIn("PENDIENTE DE VALIDACIÓN DIAN", html_pending)
        self.assertNotIn("<svg", html_pending)

        # Aislamiento multiempresa vía API
        client = APIClient()
        client.force_authenticate(user=self.other_user)
        self.assertEqual(client.get(f"/api/pos/sales/{sale_pos.id}/receipt/html/").status_code, 404)
        self.assertEqual(client.get("/api/pos/returns/").json()["count"], 0)
