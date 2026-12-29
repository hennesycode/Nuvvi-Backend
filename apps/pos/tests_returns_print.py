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
from apps.invoicing.models import NumberingRangeSnapshot
from apps.plans.models import Plan
from apps.pos.checkout_services import confirm_pos_checkout, ensure_default_pos_payment_methods
from apps.pos.models import (
    PosConfig,
    PosEstablishment,
    PosFiscalEmissionAttempt,
    PosRefund,
    PosRegister,
    PosReturn,
    PosReturnFiscalAttempt,
    PosSale,
)
from apps.pos.print_services import build_pos_sale_receipt_html, render_pos_receipt_pdf
from apps.pos.returns_services import (
    build_pos_note_payload,
    confirm_pos_return,
    resolve_active_pos_note_resolution,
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

    def _seed_resolutions(self, company, environment, resolutions, doc_type=7):
        return NumberingRangeSnapshot.objects.create(
            company=company,
            environment=environment,
            document_type=doc_type,
            kind=NumberingRangeSnapshot.KIND_RESOLUTIONS,
            payload={"resolutions": resolutions},
            success=True,
        )

    def test_pos_note_resolver_strict_credit_debit_no_dpos_fallback_and_isolation(self):
        # Configurar DPOS (20) activo en snapshot, caja y PosConfig, más cine (25) y NCPE de otra empresa/ambiente.
        cfg, _ = PosConfig.objects.get_or_create(company=self.company, environment="sandbox")
        cfg.pos_resolution_number = "18760000001"
        cfg.pos_prefix = "DPOS"
        cfg.save()
        self._seed_resolutions(
            self.company,
            "sandbox",
            [
                {"type_document_id": 20, "resolution_number": "18760000001", "prefix": "DPOS", "active": True},
                {"type_document_id": 20, "resolution_number": "18760000009", "prefix": "NCPE", "active": True},
                {"type_document_id": 25, "resolution_number": "18760000025", "prefix": "CINE", "active": True},
                {
                    "type_document_id": 94,
                    "resolution_number": "18760009499",
                    "prefix": "NCPE",
                    "active": True,
                    "date_up": "2020-01-01",
                },
                {
                    "type_document_id": 94,
                    "resolution_number": "18760009498",
                    "prefix": "NCPE",
                    "active": False,
                },
                {
                    "type_document_id": 94,
                    "resolution_number": "18760009497",
                    "prefix": "NCPE",
                    "active": True,
                    "range_from": 1,
                    "range_up": 10,
                    "initial_number": 11,
                },
            ],
            doc_type=20,
        )
        # Resoluciones válidas en OTRA empresa y en OTRO ambiente (NO deben filtrarse).
        self._seed_resolutions(
            self.other_company,
            "sandbox",
            [{"type_document_id": 94, "resolution_number": "18769999401", "prefix": "NCPE", "active": True}],
            doc_type=94,
        )
        self._seed_resolutions(
            self.company,
            "production",
            [{"type_document_id": 94, "resolution_number": "18768889401", "prefix": "NCPE", "active": True}],
            doc_type=94,
        )

        # Sin resolución 94/93 válida en (self.company, sandbox) -> missing (NO DPOS, NO cine, NO otra empresa/ambiente).
        res_credit_missing = resolve_active_pos_note_resolution(
            self.company, "sandbox", PosReturn.NOTE_CREDIT, allow_remote=False
        )
        self.assertEqual(res_credit_missing["resolution_number"], "")
        self.assertEqual(res_credit_missing["prefix"], "")
        self.assertEqual(res_credit_missing["source"], "missing")

        res_debit_missing = resolve_active_pos_note_resolution(
            self.company, "sandbox", PosReturn.NOTE_DEBIT, allow_remote=False
        )
        self.assertEqual(res_debit_missing["resolution_number"], "")
        self.assertEqual(res_debit_missing["source"], "missing")

        # Agregar resoluciones válidas 94 (NCPE) y 93 (NDPE) en (self.company, sandbox).
        self._seed_resolutions(
            self.company,
            "sandbox",
            [
                {"type_document_id": 94, "resolution_number": "18760009401", "prefix": "NCPE", "active": True},
                {"type_document_id": 93, "resolution_number": "18760009301", "prefix": "NDPE", "active": True},
            ],
            doc_type=94,
        )
        res_credit = resolve_active_pos_note_resolution(self.company, "sandbox", PosReturn.NOTE_CREDIT, allow_remote=False)
        self.assertEqual(res_credit["type_document_id"], 94)
        self.assertEqual(res_credit["resolution_number"], "18760009401")
        self.assertEqual(res_credit["prefix"], "NCPE")

        res_debit = resolve_active_pos_note_resolution(self.company, "sandbox", PosReturn.NOTE_DEBIT, allow_remote=False)
        self.assertEqual(res_debit["type_document_id"], 93)
        self.assertEqual(res_debit["resolution_number"], "18760009301")
        self.assertEqual(res_debit["prefix"], "NDPE")

        # Verificar que build_pos_note_payload usa NCPE/NDPE y nunca DPOS.
        sale = self._make_confirmed_sale(qty="2")
        orig_line = sale.lines.first()
        r_nc = confirm_pos_return(
            company=self.company,
            sale_id=str(sale.id),
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            operation_kind=PosReturn.OP_PARTIAL_RETURN,
            lines_input=[{"original_line_id": str(orig_line.id), "quantity": "1"}],
            return_to_inventory=False,
            confirm_refund_now=False,
            simulate=True,
        )["pos_return"]
        payload_nc = build_pos_note_payload(r_nc)
        self.assertEqual(payload_nc["type_document_id"], 94)
        self.assertEqual(payload_nc["prefix"], "NCPE")
        self.assertEqual(payload_nc["resolution_number"], "18760009401")

        r_nd = confirm_pos_return(
            company=self.company,
            sale_id=str(sale.id),
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            operation_kind=PosReturn.OP_DEBIT_INCREASE,
            reason_code="9",
            lines_input=[{"original_line_id": str(orig_line.id), "quantity": "1", "amount": "5000.00"}],
            return_to_inventory=False,
            confirm_refund_now=False,
            simulate=True,
        )["pos_return"]
        payload_nd = build_pos_note_payload(r_nd)
        self.assertEqual(payload_nd["type_document_id"], 93)
        self.assertEqual(payload_nd["prefix"], "NDPE")
        self.assertEqual(payload_nd["resolution_number"], "18760009301")

    def test_missing_pos_note_resolution_blocks_409_before_refund_stock_and_quota(self):
        # Solo existe DPOS (20) en caja/snapshot, NO existe NCPE (94) ni NDPE (93).
        self._seed_resolutions(
            self.company,
            "sandbox",
            [{"type_document_id": 20, "resolution_number": "18760000001", "prefix": "DPOS", "active": True}],
            doc_type=20,
        )
        sale = self._make_confirmed_sale(qty="2")
        orig_line = sale.lines.first()
        self.shift.refresh_from_db()
        self.balance.refresh_from_db()
        cash_before = self.shift.expected_cash_amount
        committed_before = self.balance.committed_documents
        consumed_before = self.balance.consumed_documents
        stock_before = StockBalance.objects.get(variant=self.var, location=self.loc).quantity
        in_movements_before = StockMovement.objects.filter(company=self.company, movement_type=StockMovement.IN).count()

        with patch("apps.invoicing.emission._connection", side_effect=RuntimeError("no remote")):
            with self.assertRaises(PosError) as ctx:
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
                    simulate=False,
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.code, "pos_note_resolution_missing")

        # Ningún efecto secundario debe haberse persistido.
        self.assertEqual(PosReturn.objects.filter(company=self.company).count(), 0)
        self.assertEqual(PosRefund.objects.filter(company=self.company).count(), 0)
        self.shift.refresh_from_db()
        self.balance.refresh_from_db()
        self.assertEqual(self.shift.expected_cash_amount, cash_before)
        self.assertEqual(self.balance.committed_documents, committed_before)
        self.assertEqual(self.balance.consumed_documents, consumed_before)
        self.assertEqual(StockBalance.objects.get(variant=self.var, location=self.loc).quantity, stock_before)
        self.assertEqual(
            StockMovement.objects.filter(company=self.company, movement_type=StockMovement.IN).count(),
            in_movements_before,
        )

        # Endpoint HTTP también debe devolver 409.
        client = APIClient()
        client.force_authenticate(user=self.owner)
        with patch("apps.invoicing.emission._connection", side_effect=RuntimeError("no remote")):
            resp = client.post(
                "/api/pos/returns/",
                {
                    "sale_id": str(sale.id),
                    "register_id": str(self.reg.id),
                    "idempotency_key": str(uuid.uuid4()),
                    "operation_kind": PosReturn.OP_PARTIAL_RETURN,
                    "lines": [{"original_line_id": str(orig_line.id), "quantity": "1"}],
                    "return_to_inventory": True,
                    "refunds": [{"payment_method_id": str(self.methods["CASH"].id), "amount": "50000.00"}],
                    "simulate": False,
                },
                format="json",
            )
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json().get("code"), "pos_note_resolution_missing")

    def test_remote_resolutions_fetch_caches_ncpe_and_ignores_dpos(self):
        fake_conn = MatiasConnection(environment="sandbox", enabled=True, base_url="https://sandbox.example", encrypted_access_token="enc")
        fake_link = CompanyProviderLink(company=self.company, matias_client_uuid="cli-123", environment="sandbox")
        with patch("apps.invoicing.emission._connection", return_value=(fake_conn, fake_link)), patch(
            "apps.pos.returns_services.decrypt_secret", return_value="tok"
        ), patch(
            "apps.pos.returns_services.matias_request",
            return_value={
                "ok": True,
                "status_code": 200,
                "data": {
                    "dataRecords": {
                        "data": [
                            {"id": 1, "type_document_id": 20, "resolution_number": "18760000001", "prefix": "DPOS", "active": 1},
                            {"id": 2, "type_document_id": 94, "resolution_number": "18760009455", "prefix": "NCPE", "active": 1},
                        ]
                    }
                },
            },
        ) as mock_req:
            resolved = resolve_active_pos_note_resolution(self.company, "sandbox", PosReturn.NOTE_CREDIT)
        self.assertEqual(resolved["type_document_id"], 94)
        self.assertEqual(resolved["resolution_number"], "18760009455")
        self.assertEqual(resolved["prefix"], "NCPE")
        self.assertEqual(resolved["source"], "provider")
        self.assertIn("/resolutions?", mock_req.call_args.args[1])
        self.assertTrue(
            NumberingRangeSnapshot.objects.filter(
                company=self.company, environment="sandbox", document_type=94, success=True
            ).exists()
        )

    def test_uncertain_retry_reconciles_safely_rotates_uuid_with_ncpe_and_protects_accepted(self):
        sale = self._make_confirmed_sale(qty="3")
        fake_conn = MatiasConnection(environment="sandbox", enabled=True, base_url="https://sandbox.example", encrypted_access_token="enc")
        fake_link = CompanyProviderLink(company=self.company, matias_client_uuid="cli-123", environment="sandbox")

        # Crear una devolución real en UNCERTAIN (sin aceptar aún).
        ret = PosReturn.objects.create(
            company=self.company,
            environment="sandbox",
            return_number="DEV-000900",
            original_sale=sale,
            original_fiscal_number=sale.fiscal_number or sale.sale_number,
            original_cude=sale.cude,
            establishment=self.est,
            register=self.reg,
            shift=self.shift,
            original_shift=sale.shift,
            cashier=self.owner,
            operation_kind=PosReturn.OP_PARTIAL_RETURN,
            note_kind=PosReturn.NOTE_CREDIT,
            reason_code="1",
            document_uuid=uuid.uuid4(),
            commercial_status="confirmed",
            fiscal_status=PosSale.FISCAL_UNCERTAIN,
            refund_status=PosReturn.REFUND_COMPLETED,
            inventory_status=PosReturn.INV_PENDING,
            return_to_inventory=True,
            target_location=self.loc,
            subtotal_net=Decimal("42016.81"),
            tax_total=Decimal("7983.19"),
            total=Decimal("50000.00"),
            refunded_total=Decimal("50000.00"),
            quota_balance=self.balance,
            quota_state="reserved",
            idempotency_key=uuid.uuid4(),
        )
        old_uuid = ret.document_uuid
        att1 = PosReturnFiscalAttempt.objects.create(
            company=self.company,
            environment="sandbox",
            pos_return=ret,
            note_kind=PosReturn.NOTE_CREDIT,
            attempt_number=1,
            document_uuid=old_uuid,
            matias_uuid="remote-uncertain-1",
            status=PosFiscalEmissionAttempt.STATUS_UNCERTAIN,
            payload={"type_document_id": 94},
            simulated=False,
            created_by=self.owner,
        )

        # (a) Respuesta 5xx ambigua -> mantiene UNCERTAIN, no rota UUID ni reemite.
        with patch("apps.invoicing.emission._connection", return_value=(fake_conn, fake_link)), patch(
            "apps.pos.returns_services.decrypt_secret", return_value="tok"
        ), patch(
            "apps.pos.returns_services.query_matias_status",
            return_value={"response": {"ok": False, "status_code": 502, "data": {}}, "classification": "uncertain", "code": "502", "extracted": {}},
        ):
            still_unc = retry_or_reconcile_pos_return_fiscal(company=self.company, return_id=str(ret.id), user=self.owner)
        self.assertEqual(still_unc.fiscal_status, PosSale.FISCAL_UNCERTAIN)
        self.assertEqual(still_unc.document_uuid, old_uuid)
        self.assertEqual(still_unc.fiscal_attempts.count(), 1)

        # (b) Ausencia confirmada en TODOS los UUIDs pero SIN resolución NCPE -> 409 sin rotar UUID ni tocar intento previo.
        self._seed_resolutions(
            self.company,
            "sandbox",
            [{"type_document_id": 20, "resolution_number": "18760000001", "prefix": "DPOS", "active": True}],
            doc_type=20,
        )
        not_found_resp = {
            "response": {"ok": True, "status_code": 200, "data": {"success": True, "dataRecord": None}},
            "classification": "uncertain",
            "code": "UNCONFIRMED",
            "extracted": {},
        }
        with patch("apps.invoicing.emission._connection", return_value=(fake_conn, fake_link)), patch(
            "apps.pos.returns_services.decrypt_secret", return_value="tok"
        ), patch("apps.pos.returns_services.query_matias_status", return_value=not_found_resp), patch(
            "apps.pos.returns_services.matias_request", return_value={"ok": True, "status_code": 200, "data": {"dataRecords": {"data": []}}}
        ):
            with self.assertRaises(PosError) as ctx_retry:
                retry_or_reconcile_pos_return_fiscal(company=self.company, return_id=str(ret.id), user=self.owner)
        self.assertEqual(ctx_retry.exception.status_code, 409)
        self.assertEqual(ctx_retry.exception.code, "pos_note_resolution_missing")
        ret.refresh_from_db()
        att1.refresh_from_db()
        self.assertEqual(ret.fiscal_status, PosSale.FISCAL_UNCERTAIN)
        self.assertEqual(ret.document_uuid, old_uuid)
        self.assertEqual(att1.status, PosFiscalEmissionAttempt.STATUS_UNCERTAIN)

        # (c) Ahora existe resolución NCPE (94) -> rota UUID, reconstruye payload NCPE (no DPOS) y emite aceptado.
        self._seed_resolutions(
            self.company,
            "sandbox",
            [{"type_document_id": 94, "resolution_number": "18760009401", "prefix": "NCPE", "active": True}],
            doc_type=94,
        )
        with patch("apps.invoicing.emission._connection", return_value=(fake_conn, fake_link)), patch(
            "apps.invoicing.emission.emission_enabled_for", return_value=True
        ), patch("apps.pos.returns_services.decrypt_secret", return_value="tok"), patch(
            "apps.pos.returns_services.query_matias_status", return_value=not_found_resp
        ), patch(
            "apps.pos.returns_services.matias_request",
            return_value={
                "ok": True,
                "status_code": 200,
                "data": {
                    "uuid": "remote-accepted-2",
                    "document_number": "NCPE1",
                    "XmlDocumentKey": "cude-ncpe-1",
                    "response": {"IsValid": "true", "StatusCode": "00", "StatusMessage": "Autorizada"},
                },
            },
        ) as mock_emit:
            accepted = retry_or_reconcile_pos_return_fiscal(company=self.company, return_id=str(ret.id), user=self.owner)
        self.assertEqual(accepted.fiscal_status, PosSale.FISCAL_ACCEPTED)
        self.assertEqual(accepted.fiscal_number, "NCPE1")
        self.assertNotEqual(accepted.document_uuid, old_uuid)
        emitted_payload = mock_emit.call_args.kwargs["payload"]
        self.assertEqual(emitted_payload["type_document_id"], 94)
        self.assertEqual(emitted_payload["prefix"], "NCPE")
        self.assertEqual(emitted_payload["resolution_number"], "18760009401")
        att1.refresh_from_db()
        self.assertEqual(att1.status, PosFiscalEmissionAttempt.STATUS_FAILED)

        # (d) Protección de documento ya aceptado (ej. DEV-000001): no vuelve a llamar a MATIAS ni crea intentos.
        attempts_before = accepted.fiscal_attempts.count()
        with patch("apps.pos.returns_services.query_matias_status") as mock_q, patch(
            "apps.pos.returns_services.matias_request"
        ) as mock_m:
            untouched = retry_or_reconcile_pos_return_fiscal(company=self.company, return_id=str(accepted.id), user=self.owner)
        self.assertEqual(untouched.fiscal_number, "NCPE1")
        self.assertEqual(untouched.fiscal_attempts.count(), attempts_before)
        mock_q.assert_not_called()
        mock_m.assert_not_called()

        # (e) Reconciliación directa por UUID secundario (extra_res["extracted"], no ["primary"]).
        ret2 = PosReturn.objects.create(
            company=self.company,
            environment="sandbox",
            return_number="DEV-000901",
            original_sale=sale,
            original_fiscal_number=sale.fiscal_number or sale.sale_number,
            original_cude=sale.cude,
            establishment=self.est,
            register=self.reg,
            shift=self.shift,
            original_shift=sale.shift,
            cashier=self.owner,
            operation_kind=PosReturn.OP_PARTIAL_RETURN,
            note_kind=PosReturn.NOTE_CREDIT,
            reason_code="1",
            document_uuid=uuid.uuid4(),
            commercial_status="confirmed",
            fiscal_status=PosSale.FISCAL_UNCERTAIN,
            refund_status=PosReturn.REFUND_COMPLETED,
            inventory_status=PosReturn.INV_NONE,
            return_to_inventory=False,
            subtotal_net=Decimal("42016.81"),
            tax_total=Decimal("7983.19"),
            total=Decimal("50000.00"),
            refunded_total=Decimal("50000.00"),
            quota_balance=self.balance,
            quota_state="reserved",
            idempotency_key=uuid.uuid4(),
        )
        PosReturnFiscalAttempt.objects.create(
            company=self.company,
            environment="sandbox",
            pos_return=ret2,
            note_kind=PosReturn.NOTE_CREDIT,
            attempt_number=1,
            document_uuid=ret2.document_uuid,
            matias_uuid="missing-remote-uuid",
            status=PosFiscalEmissionAttempt.STATUS_UNCERTAIN,
            payload={"type_document_id": 94},
            simulated=False,
            created_by=self.owner,
        )
        accepted_lookup_resp = {
            "response": {"ok": True, "status_code": 200, "data": {}},
            "classification": "accepted",
            "code": "00",
            "extracted": {
                "raw": {"XmlDocumentKey": "cude-extra-uuid"},
                "fiscal": {"StatusCode": "00", "StatusMessage": "Validada"},
                "cufe": "cude-extra-uuid",
                "fiscal_number": "NCPE9",
            },
        }
        with patch("apps.invoicing.emission._connection", return_value=(fake_conn, fake_link)), patch(
            "apps.pos.returns_services.decrypt_secret", return_value="tok"
        ), patch("apps.pos.returns_services.query_matias_status", side_effect=[not_found_resp, accepted_lookup_resp]), patch(
            "apps.pos.returns_services.matias_request"
        ) as mock_no_emit:
            reconciled = retry_or_reconcile_pos_return_fiscal(company=self.company, return_id=str(ret2.id), user=self.owner)
        self.assertEqual(reconciled.fiscal_status, PosSale.FISCAL_ACCEPTED)
        self.assertEqual(reconciled.fiscal_number, "NCPE9")
        self.assertEqual(reconciled.cude, "cude-extra-uuid")
        mock_no_emit.assert_not_called()

    def test_untaxed_pos_return_note_sets_tax_exclusive_amount_zero(self):
        self._seed_resolutions(
            self.company,
            "sandbox",
            [{"type_document_id": 94, "resolution_number": "18760009401", "prefix": "NCPE", "active": True}],
            doc_type=94,
        )
        prod_nt = Product.objects.create(company=self.company, name="QA CUADERNO PRUEBA", unit=self.unit, tax_behavior=Product.TAX_EXCLUDED)
        var_nt = ProductVariant.objects.create(
            company=self.company,
            product=prod_nt,
            sku="CUA-RET",
            base_price=Decimal("10000.0000"),
            final_price=Decimal("10000.0000"),
            price_includes_tax=False,
            is_default=True,
        )
        StockBalance.objects.create(company=self.company, variant=var_nt, location=self.loc, quantity=Decimal("10.000"))
        sale_nt = confirm_pos_checkout(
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
                        "product_id": prod_nt.id,
                        "variant_id": var_nt.id,
                        "quantity": "2",
                        "unit_price": "10000.0000",
                        "price_includes_tax": False,
                    }
                ],
            },
            simulate=True,
            simulation_scenario="success",
        )["sale"]
        ret_nt = confirm_pos_return(
            company=self.company,
            sale_id=str(sale_nt.id),
            register_id=str(self.reg.id),
            user=self.owner,
            idempotency_key=str(uuid.uuid4()),
            operation_kind=PosReturn.OP_PARTIAL_RETURN,
            lines_input=[{"original_line_id": str(sale_nt.lines.first().id), "quantity": "1"}],
            return_to_inventory=False,
            confirm_refund_now=False,
            simulate=True,
        )["pos_return"]
        payload = build_pos_note_payload(ret_nt)
        self.assertEqual(payload["type_document_id"], 94)
        self.assertEqual(payload["prefix"], "NCPE")
        self.assertEqual(payload["legal_monetary_totals"]["line_extension_amount"], "10000.00")
        self.assertEqual(payload["legal_monetary_totals"]["tax_exclusive_amount"], "0.00")
        self.assertEqual(payload["legal_monetary_totals"]["tax_inclusive_amount"], "10000.00")
        self.assertNotIn("tax_totals", payload)
