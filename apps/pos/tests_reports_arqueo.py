from __future__ import annotations

from decimal import Decimal
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.billing.models import SubscriptionModuleBalance
from apps.companies.models import Company
from apps.inventory.models import InventoryUnit, Product, ProductTax, ProductVariant, StockBalance, StorageLocation, Warehouse
from apps.plans.models import Plan
from apps.pos.checkout_services import confirm_pos_checkout, ensure_default_pos_payment_methods
from apps.pos.models import PosCashMovement, PosConfig, PosEstablishment, PosRegister, PosSale, PosShift
from apps.pos.print_services import build_shift_close_receipt_html, render_pos_receipt_pdf
from apps.pos.reports_services import export_pos_reports, get_pos_control_center, get_pos_reports, get_pos_smart_recovery_summary
from apps.pos.returns_services import confirm_pos_return
from apps.pos.services import PosError, close_pos_shift, open_pos_shift, reconcile_shift_cash, register_shift_cash_movement
from apps.subscriptions.models import Subscription
from apps.tenants.models import Tenant, TenantUser

User = get_user_model()


class PosArqueoReportsSupervisionTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email="rep-owner@nuvvi.local", password="Password123!")
        self.cashier = User.objects.create_user(email="rep-cashier@nuvvi.local", password="Password123!")
        self.other_user = User.objects.create_user(email="rep-other@nuvvi.local", password="Password123!")

        self.tenant = Tenant.objects.create(name="Tenant Reports", status=Tenant.Status.ACTIVE)
        TenantUser.objects.create(tenant=self.tenant, user=self.owner, role=TenantUser.Role.OWNER, is_active=True)
        TenantUser.objects.create(tenant=self.tenant, user=self.cashier, role=TenantUser.Role.CASHIER, is_active=True)
        self.company = Company.objects.create(
            tenant=self.tenant,
            owner_user=self.owner,
            legal_name="SUPERMERCADO REPORTES SAS",
            nit="900870870",
            email="rep@nuvvi.local",
            environment="sandbox",
        )

        self.other_tenant = Tenant.objects.create(name="Other Rep", status=Tenant.Status.ACTIVE)
        TenantUser.objects.create(tenant=self.other_tenant, user=self.other_user, role=TenantUser.Role.OWNER, is_active=True)
        self.other_company = Company.objects.create(
            tenant=self.other_tenant,
            owner_user=self.other_user,
            legal_name="OTRA REP SAS",
            nit="900880880",
            email="other-rep@nuvvi.local",
            environment="sandbox",
        )

        now = timezone.now()
        self.plan = Plan.objects.create(code="QA-REP", name="Plan QA Reports")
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
            quota=100,
            consumed_documents=0,
            committed_documents=0,
            period_starts_at=now - timezone.timedelta(days=1),
            period_ends_at=now + timezone.timedelta(days=30),
            status=SubscriptionModuleBalance.Status.ACTIVE,
        )

        self.wh = Warehouse.objects.create(company=self.company, name="Principal", code="P1")
        self.loc = StorageLocation.objects.create(company=self.company, warehouse=self.wh, name="Piso", code="L1")
        self.est = PosEstablishment.objects.create(
            company=self.company, environment="sandbox", name="Sede Norte", code="SN1", warehouse=self.wh, default_location=self.loc
        )
        self.reg = PosRegister.objects.create(
            company=self.company,
            environment="sandbox",
            establishment=self.est,
            location=self.loc,
            name="Caja 1",
            terminal_number="CJ01",
            sales_code_prefix="POS",
        )
        self.unit = InventoryUnit.objects.create(
            company=self.company, name="Unidad", code="94", matias_unit_id="70", quantity_precision=0
        )
        self.prod = Product.objects.create(company=self.company, name="Café 500g", unit=self.unit, tax_behavior=Product.TAX_TAXED)
        ProductTax.objects.create(company=self.company, product=self.prod, tax_id="1", code="01", name="IVA 19%", rate=Decimal("19.0000"))
        self.var = ProductVariant.objects.create(
            company=self.company,
            product=self.prod,
            sku="CAF-500",
            base_price=Decimal("50000.0000"),
            final_price=Decimal("50000.0000"),
            price_includes_tax=True,
            is_default=True,
        )
        StockBalance.objects.create(company=self.company, variant=self.var, location=self.loc, quantity=Decimal("50.000"))
        self.methods = {m.code: m for m in ensure_default_pos_payment_methods(self.company)}

    def _sell(self, qty="2", cash_amt="100000.00", card_amt="0.00", scenario="success"):
        payments = []
        if Decimal(card_amt) > 0:
            payments.append({"payment_method_id": str(self.methods["DEBIT_CARD"].id), "received_amount": card_amt, "reference": "CRD-1"})
        if Decimal(cash_amt) > 0:
            payments.append({"payment_method_id": str(self.methods["CASH"].id), "received_amount": cash_amt})
        return confirm_pos_checkout(
            company=self.company,
            register_id=str(self.reg.id),
            user=self.cashier,
            idempotency_key=str(uuid.uuid4()),
            payments_input=payments,
            document_mode="pos_equivalent",
            cart_payload={
                "register_id": str(self.reg.id),
                "customer_name": "Consumidor final",
                "customer_dni": "222222222222",
                "lines": [
                    {
                        "product_id": self.prod.id,
                        "variant_id": self.var.id,
                        "quantity": qty,
                        "unit_price": "50000.0000",
                        "price_includes_tax": True,
                    }
                ],
            },
            simulate=True,
            simulation_scenario=scenario,
        )["sale"]

    def test_exact_close_by_denominations_shortage_overage_and_idempotency(self):
        shift = open_pos_shift(
            company=self.company, register_id=self.reg.id, cashier=self.cashier, opening_cash_amount=Decimal("100000.00")
        )
        # Venta combinada ($60.000 tarjeta + $50.000 efectivo -> $40.000 efectivo neto, $10.000 cambio)
        self._sell(qty="2", cash_amt="50000.00", card_amt="60000.00")
        # Ingreso +$20.000 y retiro seguridad -$30.000 => esperado = 100.000 + 40.000 + 20.000 - 30.000 = 130.000
        register_shift_cash_movement(
            company=self.company, shift_id=shift.id, movement_type=PosCashMovement.TYPE_CASH_IN, amount=Decimal("20000.00"), reason="Base extra", actor=self.owner
        )
        register_shift_cash_movement(
            company=self.company, shift_id=shift.id, movement_type=PosCashMovement.TYPE_SECURITY_DROP, amount=Decimal("30000.00"), reason="Buzón", actor=self.owner
        )

        # Verificar inmutabilidad de movimientos confirmados
        mv = shift.cash_movements.first()
        with self.assertRaises(ValueError):
            mv.delete()

        recon = reconcile_shift_cash(shift)
        self.assertEqual(recon["reconstructed_expected_cash"], Decimal("130000.00"))
        self.assertFalse(recon["integrity_mismatch"])

        # Cierre con faltante (-10.000) por cajero sin supervisor -> bloqueado
        with self.assertRaises(PosError) as ctx_sup:
            close_pos_shift(
                company=self.company,
                shift_id=shift.id,
                counted_cash_amount=Decimal("120000.00"),
                difference_reason="Faltante de prueba",
                actor=self.cashier,
            )
        self.assertEqual(ctx_sup.exception.code, "supervisor_authorization_required")

        # Cierre exacto por denominaciones (2x50000 + 1x20000 + 1x10000 = 130000) con idempotencia y entrega
        close_idem = str(uuid.uuid4())
        closed = close_pos_shift(
            company=self.company,
            shift_id=shift.id,
            denomination_counts={"50000": 2, "20000": 1, "10000": 1},
            cash_delivered_amount=Decimal("80000.00"),
            cash_kept_in_drawer=Decimal("50000.00"),
            next_shift_base_amount=Decimal("50000.00"),
            closing_idempotency_key=close_idem,
            actor=self.owner,
        )
        self.assertEqual(closed.counted_cash_amount, Decimal("130000.00"))
        self.assertEqual(closed.cash_difference, Decimal("0.00"))
        self.assertEqual(closed.cash_delivered_amount, Decimal("80000.00"))

        # Doble confirmación con mismo closing_idempotency_key -> idempotente
        replay = close_pos_shift(
            company=self.company,
            shift_id=shift.id,
            denomination_counts={"50000": 2, "20000": 1, "10000": 1},
            closing_idempotency_key=close_idem,
            actor=self.owner,
        )
        self.assertEqual(replay.id, closed.id)

        # Impresión de cierre 58mm, 80mm y Carta (no fiscal DIAN)
        for fmt in (PosConfig.PAPER_58MM, PosConfig.PAPER_80MM, PosConfig.PAPER_LETTER):
            html = build_shift_close_receipt_html(closed, paper_size=fmt)
            self.assertIn("COMPROBANTE INTERNO DE CIERRE DE CAJA", html)
            self.assertIn("NO EQUIVALE A DOCUMENTO FISCAL DIAN", html)
            pdf = render_pos_receipt_pdf(html, paper_size=fmt)
            self.assertTrue(pdf.startswith(b"%PDF"))

    def test_blind_count_midnight_pending_fiscal_reports_exports_and_isolation(self):
        cfg = self.company.pos_configs.create(
            company=self.company,
            environment="sandbox",
            blind_cash_count=True,
            require_supervisor_for_difference=True,
        ) if not PosConfig.objects.filter(company=self.company).exists() else PosConfig.objects.get(company=self.company)
        cfg.blind_cash_count = True
        cfg.save()

        shift = open_pos_shift(
            company=self.company, register_id=self.reg.id, cashier=self.cashier, opening_cash_amount=Decimal("50000.00")
        )
        # Simular turno que cruza medianoche
        PosShift.objects.filter(id=shift.id).update(opened_at=timezone.now() - timezone.timedelta(days=1))

        # Venta con timeout (documento fiscal incierto/pendiente) + venta aceptada
        self._sell(qty="1", cash_amt="50000.00", scenario="timeout")
        sale_ok = self._sell(qty="1", cash_amt="50000.00", scenario="success")

        # Arqueo ciego: cajero NO ve expected_cash_amount mientras el turno está abierto
        client = APIClient()
        client.force_authenticate(user=self.cashier)
        resp_shifts = client.get("/api/pos/shifts/?status=open").json()["results"]
        self.assertIsNone(resp_shifts[0]["expected_cash_amount"])
        self.assertTrue(resp_shifts[0]["payment_breakdown"]["blind_mode"])

        # Cajero NO puede exportar reportes (403)
        self.assertEqual(client.get("/api/pos/reports/export/?export_format=csv").status_code, 403)

        # Cierre permitido con documentos fiscales pendientes al momento del cierre
        closed = close_pos_shift(
            company=self.company,
            shift_id=shift.id,
            counted_cash_amount=Decimal("160000.00"),  # sobrante +10.000 (50k + 50k + 50k = 150k)
            difference_reason="Sobrante de prueba",
            actor=self.owner,
        )
        self.assertEqual(closed.cash_difference, Decimal("10000.00"))
        self.assertEqual(closed.pending_fiscal_count_at_close, 1)

        # Reportes y Smart Recovery
        rep = get_pos_reports(self.company, {"period": "today"})
        self.assertEqual(rep["kpis"]["sales_count"], 2)
        self.assertEqual(rep["kpis"]["pending_fiscal_docs"], 1)
        self.assertEqual(rep["fiscal_summary"]["pos_accepted"], 1)
        self.assertEqual(rep["fiscal_summary"]["pending_or_uncertain"], 1)

        ctrl = get_pos_control_center(self.company)
        self.assertEqual(ctrl["closes_with_difference"], 1)
        self.assertEqual(ctrl["pending_fiscal_docs"], 1)

        sr = get_pos_smart_recovery_summary(self.company)
        self.assertEqual(sr["counts"]["pending_sales"], 1)

        # Exportaciones autorizadas CSV, XLSX y PDF
        csv_b, _, _ = export_pos_reports(self.company, {"period": "today"}, fmt="csv")
        xlsx_b, _, _ = export_pos_reports(self.company, {"period": "today"}, fmt="xlsx")
        pdf_b, _, _ = export_pos_reports(self.company, {"period": "today"}, fmt="pdf")
        self.assertIn(b"Ventas brutas", csv_b)
        self.assertTrue(xlsx_b.startswith(b"PK"))
        self.assertTrue(pdf_b.startswith(b"%PDF"))

        # Aislamiento multiempresa
        client.force_authenticate(user=self.other_user)
        self.assertEqual(client.get(f"/api/pos/shifts/{shift.id}/detail/").status_code, 404)
        self.assertEqual(client.get("/api/pos/reports/").json()["kpis"]["sales_count"], 0)
