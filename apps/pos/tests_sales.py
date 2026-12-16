from __future__ import annotations

from decimal import Decimal
import time

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.companies.models import Company
from apps.inventory.models import (
    InventoryUnit,
    Product,
    ProductCategory,
    ProductTax,
    ProductVariant,
    StockBalance,
    StorageLocation,
    Warehouse,
)
from apps.pos.models import PosEstablishment, PosRegister, PosSale, PosShift
from apps.pos.sales_services import (
    get_pos_terminal_context,
    resume_pos_sale,
    save_or_suspend_pos_sale,
    search_pos_catalog,
    toggle_pos_favorite,
)
from apps.pos.services import PosError, open_pos_shift
from apps.tenants.models import Tenant, TenantUser

User = get_user_model()


class PosTerminalAndSalesEngineTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email="pos-owner@nuvvi.local", password="Password123!")
        self.cashier = User.objects.create_user(email="pos-cashier@nuvvi.local", password="Password123!")
        self.other_user = User.objects.create_user(email="pos-other@nuvvi.local", password="Password123!")

        self.tenant = Tenant.objects.create(name="Tenant POS Sales", status=Tenant.Status.ACTIVE)
        TenantUser.objects.create(tenant=self.tenant, user=self.owner, role=TenantUser.Role.OWNER, is_active=True)
        TenantUser.objects.create(tenant=self.tenant, user=self.cashier, role=TenantUser.Role.CASHIER, is_active=True)

        self.company = Company.objects.create(
            tenant=self.tenant,
            owner_user=self.owner,
            legal_name="SUPERMERCADO QA SAS",
            nit="900810810",
            email="pos-sales@nuvvi.local",
            environment="sandbox",
        )
        self.other_tenant = Tenant.objects.create(name="Other Sales", status=Tenant.Status.ACTIVE)
        TenantUser.objects.create(tenant=self.other_tenant, user=self.other_user, role=TenantUser.Role.OWNER, is_active=True)
        self.other_company = Company.objects.create(
            tenant=self.other_tenant,
            owner_user=self.other_user,
            legal_name="OTRA POS SAS",
            nit="900820820",
            email="pos-other@nuvvi.local",
            environment="sandbox",
        )

        self.wh = Warehouse.objects.create(company=self.company, name="Tienda", code="T1")
        self.loc = StorageLocation.objects.create(company=self.company, warehouse=self.wh, name="Piso", code="P1")
        self.est = PosEstablishment.objects.create(
            company=self.company, environment="sandbox", name="Sede 1", code="S1", warehouse=self.wh, default_location=self.loc
        )
        self.reg = PosRegister.objects.create(
            company=self.company, environment="sandbox", establishment=self.est, location=self.loc, name="Caja 1", terminal_number="CJ01"
        )
        self.shift = open_pos_shift(
            company=self.company, register_id=self.reg.id, cashier=self.owner, opening_cash_amount=Decimal("100000.00")
        )

        self.cat = ProductCategory.objects.create(company=self.company, name="Bebidas", code="BEB")
        self.unit_kg = InventoryUnit.objects.create(company=self.company, name="Kilogramo", code="KGM", matias_unit_id="70", quantity_precision=3)
        self.prod = Product.objects.create(
            company=self.company,
            name="Café Especial",
            category=self.cat,
            unit=self.unit_kg,
            tax_behavior=Product.TAX_TAXED,
        )
        ProductTax.objects.create(company=self.company, product=self.prod, tax_id="1", code="01", name="IVA 19%", rate=Decimal("19.0000"))
        self.var = ProductVariant.objects.create(
            company=self.company,
            product=self.prod,
            sku="CAF-001",
            barcode="7701234567890",
            base_price=Decimal("20000.0000"),
            final_price=Decimal("20000.0000"),
            is_default=True,
        )
        StockBalance.objects.create(company=self.company, variant=self.var, location=self.loc, quantity=Decimal("10.000"))

        self.empty_prod = Product.objects.create(company=self.company, name="Producto Agotado", tax_behavior=Product.TAX_EXCLUDED)
        self.empty_var = ProductVariant.objects.create(
            company=self.company, product=self.empty_prod, sku="AGO-001", base_price=Decimal("5000.0000"), final_price=Decimal("5000.0000"), is_default=True
        )

    def test_catalog_barcode_favorites_and_10k_pagination_performance(self):
        # Crear 10,000 referencias sintéticas por bulk_create sin cargar todo en navegador
        prods = [
            Product(company=self.company, name=f"Ref Sintética {i}", tax_behavior=Product.TAX_EXCLUDED)
            for i in range(10000)
        ]
        Product.objects.bulk_create(prods, batch_size=2000)
        created_prods = list(Product.objects.filter(company=self.company, name__startswith="Ref Sintética ").order_by("id")[:10000])
        vars_bulk = [
            ProductVariant(
                company=self.company,
                product=p,
                sku=f"SYN-{idx:05d}",
                barcode=f"779000{idx:06d}" if idx < 100 else "",
                base_price=Decimal("1000.0000"),
                final_price=Decimal("1000.0000"),
                is_default=True,
            )
            for idx, p in enumerate(created_prods)
        ]
        ProductVariant.objects.bulk_create(vars_bulk, batch_size=2000)

        t0 = time.perf_counter()
        page_res = search_pos_catalog(company=self.company, register=self.reg, page=1, page_size=24)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        self.assertEqual(len(page_res["results"]), 24)
        self.assertGreaterEqual(page_res["total"], 10000)
        self.assertTrue(page_res["has_next"])
        self.assertLess(elapsed_ms, 3000)

        # Búsqueda exacta por código de barras
        exact = search_pos_catalog(company=self.company, register=self.reg, query="7701234567890")
        self.assertIsNotNone(exact["exact_match"])
        self.assertEqual(exact["exact_match"]["variant"]["sku"], "CAF-001")

        # Favoritos sin alterar categoría original
        self.assertTrue(toggle_pos_favorite(company=self.company, product_id=self.prod.id, variant_id=self.var.id, user=self.owner))
        fav_res = search_pos_catalog(company=self.company, register=self.reg, favorites_only=True)
        self.assertEqual(fav_res["total"], 1)
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.category_id, self.cat.id)

    def test_sales_money_permissions_stock_suspend_resume_and_concurrency(self):
        # Cajero sin permiso no puede cambiar precio ni superar límite de descuento (15%)
        with self.assertRaises(PosError) as ctx_price:
            save_or_suspend_pos_sale(
                company=self.company,
                register_id=str(self.reg.id),
                user=self.cashier,
                data={"lines": [{"variant_id": self.var.id, "quantity": "1", "unit_price": "15000"}]},
            )
        self.assertEqual(ctx_price.exception.code, "price_override_forbidden")

        with self.assertRaises(PosError) as ctx_disc:
            save_or_suspend_pos_sale(
                company=self.company,
                register_id=str(self.reg.id),
                user=self.cashier,
                data={"lines": [{"variant_id": self.var.id, "quantity": "1", "discount_type": "percent", "discount_value": "30"}]},
            )
        self.assertEqual(ctx_disc.exception.code, "discount_limit_exceeded")

        # Producto agotado bloqueado
        with self.assertRaises(PosError) as ctx_stock:
            save_or_suspend_pos_sale(
                company=self.company,
                register_id=str(self.reg.id),
                user=self.owner,
                data={"lines": [{"variant_id": self.empty_var.id, "quantity": "1"}]},
            )
        self.assertEqual(ctx_stock.exception.code, "insufficient_stock")

        # Venta suspendida con cantidad decimal (1.5 kg * 20000 = 30000; -10% = 27000; +19% IVA = 32130)
        sale = save_or_suspend_pos_sale(
            company=self.company,
            register_id=str(self.reg.id),
            user=self.owner,
            suspend=True,
            data={
                "lines": [
                    {
                        "variant_id": self.var.id,
                        "quantity": "1.5",
                        "discount_type": "percent",
                        "discount_value": "10",
                    }
                ]
            },
        )
        self.assertEqual(sale.commercial_status, PosSale.COMMERCIAL_SUSPENDED)
        self.assertEqual(sale.subtotal_gross, Decimal("30000.00"))
        self.assertEqual(sale.discount_total, Decimal("3000.00"))
        self.assertEqual(sale.tax_total, Decimal("5130.00"))
        self.assertEqual(sale.total, Decimal("32130.00"))

        # Suspender NO modifica stock ni efectivo de turno
        self.assertEqual(StockBalance.objects.get(variant=self.var, location=self.loc).quantity, Decimal("10.000"))
        self.shift.refresh_from_db()
        self.assertEqual(self.shift.expected_cash_amount, Decimal("100000.00"))

        # Control de concurrencia optimista (versión desactualizada -> 409)
        with self.assertRaises(PosError) as ctx_ver:
            save_or_suspend_pos_sale(
                company=self.company,
                register_id=str(self.reg.id),
                user=self.owner,
                sale_id=str(sale.id),
                data={"version": 99, "lines": [{"variant_id": self.var.id, "quantity": "1"}]},
            )
        self.assertEqual(ctx_ver.exception.code, "version_conflict")

        # Reanudar revalidando stock
        sb = StockBalance.objects.get(variant=self.var, location=self.loc)
        sb.quantity = Decimal("1.000")
        sb.save()
        resumed = resume_pos_sale(company=self.company, sale_id=str(sale.id), register_id=str(self.reg.id), user=self.owner)
        self.assertEqual(resumed["sale"].commercial_status, PosSale.COMMERCIAL_DRAFT)
        self.assertEqual(len(resumed["stock_warnings"]), 1)

        # Aislamiento multiempresa
        other_client = APIClient()
        other_client.force_authenticate(user=self.other_user)
        iso = other_client.post(
            f"/api/pos/sales/{sale.id}/?company_id={self.other_company.id}",
            {},
            format="json",
        )
        self.assertEqual(iso.status_code, 404)

    def test_pos_avoids_double_tax_when_variant_final_price_exceeds_base_price(self):
        from apps.inventory.models import Product, ProductVariant, ProductTax

        p2 = Product.objects.create(
            company=self.company,
            name="Producto Base Mas IVA",
            unit=self.prod.unit,
            tax_behavior=Product.TAX_TAXED,
            is_active=True,
        )
        ProductTax.objects.create(
            company=self.company, product=p2, tax_id="1", code="01", name="IVA 19%", rate=Decimal("19.00")
        )
        v2 = ProductVariant.objects.create(
            company=self.company,
            product=p2,
            sku="BASE-IVA-01",
            base_price=Decimal("10000.0000"),
            final_price=Decimal("11900.0000"),
            price_includes_tax=False,
            is_default=True,
            is_active=True,
        )
        StockBalance.objects.create(company=self.company, variant=v2, location=self.loc, quantity=Decimal("10.000"))
        client = APIClient()
        client.force_authenticate(user=self.owner)
        calc = client.post(
            "/api/pos/sales/calculate/",
            {
                "register_id": str(self.reg.id),
                "lines": [{"product_id": p2.id, "variant_id": v2.id, "quantity": "2"}],
            },
            format="json",
        )
        self.assertEqual(calc.status_code, 200)
        self.assertEqual(Decimal(calc.data["subtotal_net"]), Decimal("20000.00"))
        self.assertEqual(Decimal(calc.data["tax_total"]), Decimal("3800.00"))
        self.assertEqual(Decimal(calc.data["total"]), Decimal("23800.00"))
