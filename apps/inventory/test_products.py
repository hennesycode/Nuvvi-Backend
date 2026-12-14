import shutil
import tempfile
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from queue import Queue
from threading import Barrier, Thread
from unittest.mock import patch
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from PIL import Image
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.audit.models import AuditLog
from apps.companies.models import Company
from apps.media.models import MediaAsset
from apps.media.storage import MemoryStorage, get_storage, reset_storage_cache
from apps.tenants.models import Tenant, TenantUser
from .models import (
    InventorySettings,
    InventoryUnit,
    Product,
    ProductAttribute,
    ProductAttributeValue,
    ProductBrand,
    ProductCategory,
    ProductImage,
    ProductPriceHistory,
    ProductStockPolicy,
    ProductTax,
    ProductVariant,
    StockBalance,
    StockMovement,
    StorageLocation,
    Warehouse,
)
from .product_services import build_matias_line_payload


def _create_company(*, name="Company", nit="111", tenant=None, owner_user=None, environment="sandbox"):
    return Company.objects.create(
        tenant=tenant or Tenant.objects.create(name=f"Tenant {name}"),
        owner_user=owner_user,
        environment=environment,
        legal_name=name,
        nit=nit,
        email=f"{name.lower().replace(' ', '-')}@nuvvi.test",
        owner_first_name="A",
        owner_last_name="B",
        country_id="1",
        city_id="1",
        address="A",
        mobile="1",
    )


def _png_bytes(width=800, height=600, color=(20, 40, 60)):
    buffer = BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _jpeg_bytes(width=400, height=300):
    buffer = BytesIO()
    Image.new("RGB", (width, height), (120, 30, 90)).save(buffer, format="JPEG")
    return buffer.getvalue()


class ProductTestBase(TestCase):
    def setUp(self):
        self.media_root = tempfile.mkdtemp(prefix="nuvvi-products-")
        self.media_override = override_settings(
            MIDDLEWARE=[],
            MEDIA_ROOT=self.media_root,
            MEDIA_STORAGE_BACKEND="memory",
            MEDIA_STORAGE_REQUIRED=False,
        )
        self.media_override.enable()
        MemoryStorage.clear()
        reset_storage_cache()
        self.addCleanup(self.media_override.disable)
        self.addCleanup(shutil.rmtree, self.media_root, True)

        self.user = User.objects.create_user(email="owner@example.com", password="secret", full_name="Owner")
        self.tenant = Tenant.objects.create(name="Tenant")
        self.company = _create_company(tenant=self.tenant, owner_user=self.user)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

        self.category = ProductCategory.objects.create(company=self.company, name="Ropa")
        self.brand = ProductBrand.objects.create(company=self.company, name="Nuvvi")
        self.unit = InventoryUnit.objects.create(
            company=self.company, matias_unit_id="94", code="94", name="Unidad"
        )
        self.warehouse = Warehouse.objects.create(company=self.company, code="MAIN", name="Principal", is_default=True)
        self.location = StorageLocation.objects.create(
            company=self.company, warehouse=self.warehouse, code="A-1", name="Posición", is_default=True
        )
        self.color = ProductAttribute.objects.create(company=self.company, name="Color", code="color")
        self.red = ProductAttributeValue.objects.create(attribute=self.color, value="Rojo")
        self.blue = ProductAttributeValue.objects.create(attribute=self.color, value="Azul")
        self.size = ProductAttribute.objects.create(company=self.company, name="Talla", code="talla")
        self.small = ProductAttributeValue.objects.create(attribute=self.size, value="S")
        self.medium = ProductAttributeValue.objects.create(attribute=self.size, value="M")
        self.settings = InventorySettings.objects.create(
            company=self.company, auto_generate_sku=True, sku_prefix="CAM", sku_next_number=1
        )

    # ------------------------------------------------------------------ helpers
    def payload(self, **overrides):
        data = {
            "name": "Camiseta",
            "description": "",
            "commercial_reference": "",
            "model_name": "",
            "category": self.category.pk,
            "brand": self.brand.pk,
            "unit": self.unit.pk,
            "identification_standard_id": "4",
            "product_type": "simple",
            "tax_behavior": "taxed",
            "taxes": [{"tax_id": "1", "rate": "19.0000", "fixed_amount": "0"}],
            "variants": [
                {
                    "sku": "",
                    "barcode": "",
                    "cost": "100000",
                    "price_mode": "direct",
                    "price_value": "130000",
                    "price_includes_tax": False,
                    "is_active": True,
                }
            ],
            "stock_policy": {"min_stock": "5"},
        }
        data.update(overrides)
        return data

    def variant_payload(self, **overrides):
        attributes = [
            {"attribute": self.color.pk, "values": [self.red.pk, self.blue.pk]},
            {"attribute": self.size.pk, "values": [self.small.pk, self.medium.pk]},
        ]
        variants = [
            {"sku": "", "barcode": "", "attribute_value_ids": [value.pk, size.pk],
             "cost": "10000", "price_mode": "direct", "price_value": "15000",
             "price_includes_tax": False, "is_active": True}
            for value, size in (
                (self.red, self.small), (self.red, self.medium),
                (self.blue, self.small), (self.blue, self.medium),
            )
        ]
        data = self.payload(
            name="Camiseta estampada",
            product_type="variant",
            attributes=attributes,
            variants=variants,
            taxes=[],
        )
        data.update(overrides)
        return data

    def create_product(self, **overrides):
        response = self.client.post("/api/inventory/products/", self.payload(**overrides), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return Product.objects.get(pk=response.data["id"])

    def create_variant_product(self, **overrides):
        response = self.client.post("/api/inventory/products/", self.variant_payload(**overrides), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return Product.objects.get(pk=response.data["id"])

    def add_member(self, role, email=None):
        user = User.objects.create_user(
            email=email or f"{role}-{uuid4().hex[:6]}@example.com", password="secret", full_name=role
        )
        TenantUser.objects.create(tenant=self.tenant, user=user, role=role)
        return user

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client


class ProductPricingTests(ProductTestBase):
    def test_direct_price_with_percentage_tax(self):
        product = self.create_product()
        variant = product.variants.get()
        self.assertEqual(variant.base_price, Decimal("130000.0000"))
        self.assertEqual(variant.final_price, Decimal("154700.0000"))
        self.assertEqual(variant.tax_amount, Decimal("24700.0000"))
        self.assertEqual(variant.margin_percent, Decimal("23.0769"))
        self.assertEqual(variant.markup_percent, Decimal("30.0000"))
        self.assertEqual(product.taxes.get().rate, Decimal("19.0000"))

    def test_direct_price_with_tax_included(self):
        product = self.create_product(
            variants=[{"sku": "", "barcode": "", "cost": "100000", "price_mode": "direct",
                       "price_value": "154700", "price_includes_tax": True}]
        )
        variant = product.variants.get()
        self.assertEqual(variant.base_price, Decimal("130000.0000"))
        self.assertEqual(variant.final_price, Decimal("154700.0000"))
        self.assertEqual(variant.tax_amount, Decimal("24700.0000"))

    def test_multiple_taxes_percentage_and_fixed(self):
        product = self.create_product(
            taxes=[
                {"tax_id": "1", "rate": "19.0000", "fixed_amount": "0"},
                {"tax_id": "2", "rate": "5.0000", "fixed_amount": "1000"},
            ],
            variants=[{"sku": "", "cost": "100000", "price_mode": "direct",
                       "price_value": "100000", "price_includes_tax": False}],
        )
        variant = product.variants.get()
        self.assertEqual(variant.base_price, Decimal("100000.0000"))
        self.assertEqual(variant.final_price, Decimal("125000.0000"))
        self.assertEqual(variant.tax_amount, Decimal("25000.0000"))
        self.assertEqual(product.taxes.count(), 2)

    def test_markup_mode(self):
        product = self.create_product(
            taxes=[],
            variants=[{"sku": "", "barcode": "", "cost": "100000", "price_mode": "markup",
                       "price_value": "30", "price_includes_tax": False}],
        )
        variant = product.variants.get()
        self.assertEqual(variant.base_price, Decimal("130000.0000"))
        self.assertEqual(variant.final_price, Decimal("130000.0000"))
        self.assertEqual(variant.markup_percent, Decimal("30.0000"))
        self.assertEqual(variant.margin_percent, Decimal("23.0769"))

    def test_margin_mode(self):
        product = self.create_product(
            taxes=[{"tax_id": "1", "rate": "19.0000", "fixed_amount": "0"}],
            variants=[{"sku": "", "barcode": "", "cost": "100000", "price_mode": "margin",
                       "price_value": "20", "price_includes_tax": False}],
        )
        variant = product.variants.get()
        self.assertEqual(variant.base_price, Decimal("125000.0000"))
        self.assertEqual(variant.final_price, Decimal("148750.0000"))
        self.assertEqual(variant.tax_amount, Decimal("23750.0000"))
        self.assertEqual(variant.margin_percent, Decimal("20.0000"))

    def test_margin_of_100_percent_is_rejected(self):
        response = self.client.post(
            "/api/inventory/products/",
            self.payload(variants=[{"sku": "", "cost": "100", "price_mode": "margin", "price_value": "100"}]),
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("price_value", response.data["variants"][0])

    def test_exempt_and_excluded_require_empty_taxes(self):
        for behavior in ("exempt", "excluded"):
            response = self.client.post(
                "/api/inventory/products/",
                self.payload(name=f"Producto {behavior}", tax_behavior=behavior, taxes=[]),
                format="json",
            )
            self.assertEqual(response.status_code, 201, response.data)
            product = Product.objects.get(pk=response.data["id"])
            self.assertEqual(product.tax_behavior, behavior)
            variant = product.variants.get()
            self.assertEqual(variant.final_price, variant.base_price)
            self.assertEqual(variant.tax_amount, Decimal("0.0000"))

        response = self.client.post(
            "/api/inventory/products/",
            self.payload(name="Exento con IVA", tax_behavior="exempt",
                         taxes=[{"tax_id": "1", "rate": "19", "fixed_amount": "0"}]),
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("taxes", response.data)

    def test_tax_change_reprices_all_variants_and_records_history(self):
        product = self.create_variant_product(
            taxes=[{"tax_id": "1", "rate": "19.0000", "fixed_amount": "0"}]
        )
        before = {variant.sku: variant.final_price for variant in product.variants.all()}
        response = self.client.patch(
            f"/api/inventory/products/{product.pk}/",
            {"taxes": [{"tax_id": "1", "rate": "10.0000", "fixed_amount": "0"}]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        product.refresh_from_db()
        for variant in product.variants.all():
            self.assertEqual(variant.final_price, Decimal("16500.0000"))
            self.assertNotEqual(before[variant.sku], variant.final_price)
        self.assertEqual(
            ProductPriceHistory.objects.filter(product=product, reason="impuestos_actualizados").count(),
            product.variants.count(),
        )

    def test_switching_to_exempt_clears_taxes(self):
        product = self.create_product()
        response = self.client.patch(
            f"/api/inventory/products/{product.pk}/",
            {"tax_behavior": "exempt"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        product.refresh_from_db()
        self.assertEqual(product.taxes.count(), 0)
        variant = product.variants.get()
        self.assertEqual(variant.final_price, variant.base_price)


class ProductSkuTests(ProductTestBase):
    def test_auto_generated_sku_sequence(self):
        first = self.create_product()
        second = self.create_product(name="Pantalón")
        self.assertEqual(first.variants.get().sku, "CAM-000001")
        self.assertEqual(second.variants.get().sku, "CAM-000002")
        self.settings.refresh_from_db()
        self.assertEqual(self.settings.sku_next_number, 3)

    def test_manual_sku_is_uppercased_and_validated(self):
        product = self.create_product(
            variants=[{"sku": " cam-100.a ", "cost": "1", "price_mode": "direct", "price_value": "2"}]
        )
        self.assertEqual(product.variants.get().sku, "CAM-100.A")
        response = self.client.post(
            "/api/inventory/products/",
            self.payload(name="Inválido",
                         variants=[{"sku": "-MAL", "cost": "1", "price_mode": "direct", "price_value": "2"}]),
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("sku", response.data["variants"][0])

    def test_duplicate_sku_is_rejected_across_products(self):
        self.create_product()
        response = self.client.post(
            "/api/inventory/products/",
            self.payload(name="Otra", variants=[{"sku": "CAM-000001", "cost": "1",
                                                 "price_mode": "direct", "price_value": "2"}]),
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("sku", response.data)
        self.assertEqual(ProductVariant.objects.filter(company=self.company).count(), 1)

    def test_auto_disabled_requires_sku(self):
        self.settings.auto_generate_sku = False
        self.settings.save(update_fields=["auto_generate_sku", "updated_at"])
        response = self.client.post("/api/inventory/products/", self.payload(), format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("sku", response.data)
        response = self.client.post(
            "/api/inventory/products/",
            self.payload(variants=[{"sku": "MANUAL-1", "cost": "1", "price_mode": "direct", "price_value": "2"}]),
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)

    def test_barcode_validation_and_company_uniqueness(self):
        self.create_product(
            variants=[{"sku": "", "barcode": "ABC-1234", "cost": "1", "price_mode": "direct", "price_value": "2"}]
        )
        response = self.client.post(
            "/api/inventory/products/",
            self.payload(name="Otra", variants=[{"sku": "", "barcode": "ABC-1234", "cost": "1",
                                                 "price_mode": "direct", "price_value": "2"}]),
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("barcode", response.data)
        invalid = self.client.post(
            "/api/inventory/products/",
            self.payload(name="Mala", variants=[{"sku": "", "barcode": "ab", "cost": "1",
                                                 "price_mode": "direct", "price_value": "2"}]),
            format="json",
        )
        self.assertEqual(invalid.status_code, 400)

    def test_empty_barcode_can_repeat(self):
        self.create_product(
            variants=[{"sku": "", "barcode": "", "cost": "1", "price_mode": "direct", "price_value": "2"}]
        )
        response = self.client.post(
            "/api/inventory/products/",
            self.payload(name="Otra", variants=[{"sku": "", "barcode": "", "cost": "1",
                                                 "price_mode": "direct", "price_value": "2"}]),
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)


class ProductVariantTests(ProductTestBase):
    def test_variant_product_creates_one_variant_per_combination(self):
        product = self.create_variant_product()
        self.assertEqual(product.product_type, Product.TYPE_VARIANT)
        self.assertEqual(product.variants.count(), 4)
        self.assertEqual(product.attribute_usages.count(), 2)
        self.assertEqual({variant.combination_key for variant in product.variants.all()},
                         {f"{self.red.pk}-{self.small.pk}", f"{self.red.pk}-{self.medium.pk}",
                          f"{self.blue.pk}-{self.small.pk}", f"{self.blue.pk}-{self.medium.pk}"})
        self.assertFalse(product.variants.filter(is_default=True).exists())
        response = self.client.get(f"/api/inventory/products/{product.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["variant_count"], 4)
        self.assertTrue(response.data["has_variants"])
        self.assertEqual(len(response.data["variants"][0]["attribute_values"]), 2)
        self.assertIn("label", response.data["variants"][0]["attribute_values"][0])

    def test_duplicate_combination_is_rejected(self):
        data = self.variant_payload()
        data["variants"][1]["attribute_value_ids"] = [self.red.pk, self.small.pk]
        response = self.client.post("/api/inventory/products/", data, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("variants", response.data)

    def test_each_variant_requires_one_value_per_attribute(self):
        data = self.variant_payload()
        data["variants"][0]["attribute_value_ids"] = [self.red.pk]
        response = self.client.post("/api/inventory/products/", data, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("variants", response.data)

    def test_value_must_belong_to_declared_attribute(self):
        data = self.variant_payload()
        data["variants"][0]["attribute_value_ids"] = [self.red.pk, self.red.pk]
        response = self.client.post("/api/inventory/products/", data, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("variants", response.data)

    def test_simple_product_with_attributes_is_rejected(self):
        response = self.client.post(
            "/api/inventory/products/",
            self.payload(attributes=[{"attribute": self.color.pk, "values": [self.red.pk]}]),
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("attributes", response.data)

    def test_simple_product_always_has_default_variant(self):
        product = self.create_product()
        variant = product.variants.get()
        self.assertTrue(variant.is_default)
        self.assertEqual(variant.combination_key, "")

    def test_generate_variants_endpoint(self):
        response = self.client.post(
            "/api/inventory/products/generate-variants/",
            {"attributes": [
                {"attribute": self.color.pk, "values": [self.red.pk, self.blue.pk]},
                {"attribute": self.size.pk, "values": [self.small.pk, self.medium.pk]},
            ]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data["combinations"]), 4)
        self.assertEqual(response.data["combinations"][0]["attribute_value_ids"],
                         [self.red.pk, self.small.pk])
        self.assertEqual(response.data["combinations"][0]["labels"], ["Rojo", "S"])

    def test_generate_variants_limit_is_500(self):
        huge = ProductAttribute.objects.create(company=self.company, name="Enorme", code="enorme")
        ProductAttributeValue.objects.bulk_create(
            [ProductAttributeValue(attribute=huge, value=f"V{i}") for i in range(501)]
        )
        response = self.client.post(
            "/api/inventory/products/generate-variants/",
            {"attributes": [{"attribute": huge.pk,
                             "values": list(huge.values.values_list("pk", flat=True))}]},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("attributes", response.data)

    def test_generate_variants_rejects_foreign_attribute(self):
        other = _create_company(name="Otra", nit="999")
        foreign = ProductAttribute.objects.create(company=other, name="Ajeno", code="ajeno")
        foreign_value = ProductAttributeValue.objects.create(attribute=foreign, value="X")
        response = self.client.post(
            "/api/inventory/products/generate-variants/",
            {"attributes": [{"attribute": foreign.pk, "values": [foreign_value.pk]}]},
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_update_syncs_variants_and_deletes_removed(self):
        product = self.create_variant_product()
        kept = product.variants.order_by("id").first()
        response = self.client.patch(
            f"/api/inventory/products/{product.pk}/",
            {"variants": [
                {"id": kept.pk, "sku": kept.sku, "attribute_value_ids": [self.red.pk, self.small.pk],
                 "cost": "12000", "price_mode": "direct", "price_value": "18000"},
            ]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(product.variants.count(), 1)
        kept.refresh_from_db()
        self.assertEqual(kept.base_price, Decimal("18000.0000"))

    def test_update_can_replace_simple_variant_without_id(self):
        product = self.create_product()
        response = self.client.patch(
            f"/api/inventory/products/{product.pk}/",
            {"variants": [{"sku": "NUEVO-1", "cost": "5000", "price_mode": "direct",
                           "price_value": "9000"}]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(product.variants.count(), 1)
        variant = product.variants.get()
        self.assertEqual(variant.sku, "NUEVO-1")
        self.assertTrue(variant.is_default)

    def test_update_can_replace_all_variants_without_ids(self):
        product = self.create_variant_product()
        response = self.client.patch(
            f"/api/inventory/products/{product.pk}/",
            {"variants": [
                {"sku": "", "attribute_value_ids": [self.red.pk, self.small.pk], "cost": "1",
                 "price_mode": "direct", "price_value": "2"},
                {"sku": "", "attribute_value_ids": [self.blue.pk, self.medium.pk], "cost": "1",
                 "price_mode": "direct", "price_value": "2"},
            ]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(product.variants.count(), 2)
        self.assertEqual(
            set(product.variants.values_list("combination_key", flat=True)),
            {f"{self.red.pk}-{self.small.pk}", f"{self.blue.pk}-{self.medium.pk}"},
        )


class ProductIsolationTests(ProductTestBase):
    def setUp(self):
        super().setUp()
        self.other = _create_company(name="Otra", nit="222", tenant=self.tenant, owner_user=self.user)
        self.other_category = ProductCategory.objects.create(company=self.other, name="Ropa")
        self.other_brand = ProductBrand.objects.create(company=self.other, name="Marca")
        self.other_unit = InventoryUnit.objects.create(company=self.other, matias_unit_id="94", name="Unidad")

    def _post(self, data, company_id=None):
        return self.client.post(
            f"/api/inventory/products/?company_id={company_id or self.company.pk}",
            data,
            format="json",
        )

    def create_product(self, **overrides):
        response = self._post(self.payload(**overrides))
        self.assertEqual(response.status_code, 201, response.data)
        return Product.objects.get(pk=response.data["id"])

    def test_same_tenant_companies_are_isolated(self):
        product = self.create_product()
        response = self.client.get("/api/inventory/products/", {"company_id": self.other.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 0)
        response = self.client.get(f"/api/inventory/products/{product.pk}/", {"company_id": self.other.pk})
        self.assertEqual(response.status_code, 404)

    def test_cross_company_references_are_rejected(self):
        cases = [
            ("category", self.other_category.pk),
            ("brand", self.other_brand.pk),
            ("unit", self.other_unit.pk),
        ]
        for field, value in cases:
            response = self._post(self.payload(name=f"X {field}", **{field: value}))
            self.assertEqual(response.status_code, 400, (field, response.data))
            self.assertIn(field, response.data)

    def test_cross_company_attributes_are_rejected(self):
        foreign = ProductAttribute.objects.create(company=self.other, name="Color", code="color")
        foreign_value = ProductAttributeValue.objects.create(attribute=foreign, value="Rojo")
        data = self.payload(
            product_type="variant",
            attributes=[{"attribute": foreign.pk, "values": [foreign_value.pk]}],
            variants=[{"sku": "", "cost": "1", "price_mode": "direct", "price_value": "2",
                       "attribute_value_ids": [foreign_value.pk]}],
        )
        response = self._post(data)
        self.assertEqual(response.status_code, 400)

    def test_sku_is_unique_per_company_not_per_tenant(self):
        self.create_product(
            variants=[{"sku": "SHARED-1", "cost": "1", "price_mode": "direct", "price_value": "2"}]
        )
        response = self.client.post(
            f"/api/inventory/products/?company_id={self.other.pk}",
            self.payload(
                name="Otra empresa",
                category=None, brand=None, unit=None,
                variants=[{"sku": "SHARED-1", "cost": "1", "price_mode": "direct", "price_value": "2"}],
            ),
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(ProductVariant.objects.filter(sku="SHARED-1").count(), 2)


class ProductPermissionTests(ProductTestBase):
    def test_finance_and_warehouse_roles_see_costs(self):
        product = self.create_product()
        for role in (TenantUser.Role.ACCOUNTANT, TenantUser.Role.WAREHOUSE):
            client = self.client_for(self.add_member(role))
            response = client.get(f"/api/inventory/products/{product.pk}/")
            self.assertEqual(response.status_code, 200)
            variant = response.data["variants"][0]
            self.assertIsNotNone(variant["cost"])
            self.assertIsNotNone(variant["margin_percent"])
            response = client.get("/api/inventory/products/")
            self.assertIsNotNone(response.data["results"][0]["cost"])

    def test_cashier_developer_and_readonly_do_not_see_costs(self):
        product = self.create_product()
        for role in (TenantUser.Role.CASHIER, TenantUser.Role.DEVELOPER, TenantUser.Role.READONLY):
            client = self.client_for(self.add_member(role))
            response = client.get(f"/api/inventory/products/{product.pk}/")
            self.assertEqual(response.status_code, 200)
            variant = response.data["variants"][0]
            self.assertIsNone(variant["cost"])
            self.assertIsNone(variant["margin_percent"])
            self.assertIsNone(variant["markup_percent"])
            self.assertIsNotNone(variant["final_price"])
            listing = client.get("/api/inventory/products/")
            self.assertIsNone(listing.data["results"][0]["cost"])
            self.assertIsNone(listing.data["results"][0]["margin_percent"])
            self.assertEqual(
                client.post("/api/inventory/products/", self.payload(), format="json").status_code, 403
            )

    def test_owner_and_admin_can_write(self):
        admin = self.add_member(TenantUser.Role.ADMIN)
        client = self.client_for(admin)
        response = client.post("/api/inventory/products/", self.payload(), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(
            client.patch(f"/api/inventory/products/{response.data['id']}/", {"name": "Nuevo"}, format="json").status_code,
            200,
        )

    def test_read_roles_can_generate_combinations_but_not_write(self):
        cashier = self.client_for(self.add_member(TenantUser.Role.CASHIER))
        response = cashier.post(
            "/api/inventory/products/generate-variants/",
            {"attributes": [{"attribute": self.color.pk, "values": [self.red.pk]}]},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(cashier.post("/api/inventory/products/", self.payload(), format="json").status_code, 403)


class ProductAuditTests(ProductTestBase):
    def test_audit_failure_rolls_back_product_creation(self):
        with patch("apps.inventory.views.write_audit_log", return_value=None):
            response = self.client.post("/api/inventory/products/", self.payload(), format="json")
        self.assertEqual(response.status_code, 503)
        self.assertFalse(Product.objects.filter(company=self.company).exists())
        self.assertFalse(ProductVariant.objects.filter(company=self.company).exists())
        self.settings.refresh_from_db()
        self.assertEqual(self.settings.sku_next_number, 1)

    def test_audit_failure_rolls_back_update(self):
        product = self.create_product()
        variant = product.variants.get()
        with patch("apps.inventory.views.write_audit_log", return_value=None):
            response = self.client.patch(
                f"/api/inventory/products/{product.pk}/",
                {"variants": [{"id": variant.pk, "sku": variant.sku, "cost": "999999",
                               "price_mode": "direct", "price_value": "999999"}]},
                format="json",
            )
        self.assertEqual(response.status_code, 503)
        variant.refresh_from_db()
        self.assertEqual(variant.cost, Decimal("100000.0000"))
        self.assertEqual(variant.base_price, Decimal("130000.0000"))

    def test_audit_records_actions(self):
        product = self.create_product()
        self.client.patch(f"/api/inventory/products/{product.pk}/", {"name": "Renombrada"}, format="json")
        self.client.post(f"/api/inventory/products/{product.pk}/toggle-active/")
        self.client.post(f"/api/inventory/products/{product.pk}/duplicate/")
        actions = set(AuditLog.objects.filter(tenant=self.tenant).values_list("action", flat=True))
        self.assertTrue(
            {"inventario_producto_creado", "inventario_producto_actualizado",
             "inventario_producto_estado", "inventario_producto_duplicado"} <= actions
        )
        log = AuditLog.objects.filter(action="inventario_producto_creado").first()
        self.assertEqual(log.entity_id, product.pk)
        self.assertEqual(log.metadata["company_id"], str(self.company.pk))


class ProductImageTests(ProductTestBase):
    def upload(self, product, *, content=None, name="foto.png", content_type="image/png",
               alt_text="", is_primary=False):
        return self.client.post(
            f"/api/inventory/products/{product.pk}/images/",
            {
                "image": SimpleUploadedFile(
                    name, content if content is not None else _png_bytes(), content_type=content_type
                ),
                "alt_text": alt_text,
                "is_primary": is_primary,
            },
            format="multipart",
        )

    def test_upload_reencodes_to_webp_and_strips_metadata(self):
        product = self.create_product()
        response = self.upload(product, alt_text="Frente", is_primary=True)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["alt_text"], "Frente")
        self.assertTrue(response.data["is_primary"])
        self.assertNotIn("url", response.data)
        image = ProductImage.objects.get(pk=response.data["id"])
        self.assertIsNotNone(image.asset_id)
        asset = image.asset
        self.assertTrue(
            asset.object_key.startswith(
                f"sandbox/private/companies/{self.company.pk}/inventory/products/{product.pk}/"
            )
        )
        self.assertTrue(asset.object_key.endswith(".webp"))
        self.assertEqual(len(image.checksum), 64)
        self.assertLessEqual(image.width, 1600)
        stored = Image.open(BytesIO(get_storage().get(asset.variants["full"]["key"])))
        self.assertEqual(stored.format, "WEBP")
        self.assertEqual(stored.info.get("exif"), None)
        self.assertIn("thumbnail", asset.variants)
        thumbnail = Image.open(BytesIO(get_storage().get(asset.variants["thumbnail"]["key"])))
        self.assertLessEqual(max(thumbnail.size), 160)

    def test_jpeg_is_accepted(self):
        product = self.create_product()
        response = self.upload(product, content=_jpeg_bytes(), name="foto.jpg", content_type="image/jpeg")
        self.assertEqual(response.status_code, 201, response.data)

    def test_only_one_primary_image(self):
        product = self.create_product()
        first = self.upload(product, is_primary=True)
        second = self.upload(product, is_primary=True)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(product.images.filter(is_primary=True).count(), 1)
        self.assertEqual(product.images.get(is_primary=True).pk, second.data["id"])
        detail = self.client.get(f"/api/inventory/products/{product.pk}/")
        self.assertEqual(detail.data["primary_image_id"], second.data["id"])

    def test_first_image_becomes_primary_automatically(self):
        product = self.create_product()
        response = self.upload(product)
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data["is_primary"])

    def test_maximum_of_eight_images(self):
        product = self.create_product()
        for _ in range(8):
            self.assertEqual(self.upload(product).status_code, 201)
        response = self.upload(product)
        self.assertEqual(response.status_code, 400)
        self.assertIn("image", response.data)

    @override_settings(IMAGE_MAX_UPLOAD_MB=1)
    def test_size_and_content_type_are_validated(self):
        product = self.create_product()
        oversized = _png_bytes() + b"\0" * (2 * 1024 * 1024)
        response = self.upload(product, content=oversized)
        self.assertEqual(response.status_code, 400)
        response = self.upload(product, content=b"no soy una imagen", name="x.png")
        self.assertEqual(response.status_code, 400)
        gif = BytesIO()
        Image.new("RGB", (20, 20), (1, 2, 3)).save(gif, format="GIF")
        response = self.upload(product, content=gif.getvalue(), name="x.gif", content_type="image/gif")
        self.assertEqual(response.status_code, 400)

    def test_file_endpoint_requires_authentication_and_company(self):
        product = self.create_product()
        image_id = self.upload(product).data["id"]
        url = f"/api/inventory/products/{product.pk}/images/{image_id}/file/"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/webp")
        self.assertIn("private", response["Cache-Control"])
        self.assertTrue(response.content.startswith(b"RIFF"))
        thumb = self.client.get(url + "?thumb=1")
        self.assertEqual(thumb.status_code, 200)
        self.assertTrue(thumb.content.startswith(b"RIFF"))
        self.assertNotEqual(thumb.content, response.content)
        anonymous = APIClient()
        self.assertEqual(anonymous.get(url).status_code, 401)

        other = _create_company(name="Otra", nit="333", tenant=self.tenant, owner_user=self.user)
        response = self.client.get(url, {"company_id": other.pk})
        self.assertEqual(response.status_code, 404)

    def test_delete_removes_row_and_files_on_commit(self):
        product = self.create_product()
        image_id = self.upload(product).data["id"]
        image = ProductImage.objects.get(pk=image_id)
        asset_id = image.asset_id
        keys = [variant["key"] for variant in image.asset.variants.values()]
        other = self.upload(product).data["id"]
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(
                f"/api/inventory/products/{product.pk}/images/{image_id}/"
            )
        self.assertEqual(response.status_code, 204)
        self.assertFalse(ProductImage.objects.filter(pk=image_id).exists())
        self.assertTrue(ProductImage.objects.get(pk=other).is_primary)
        self.assertFalse(MediaAsset.objects.filter(pk=asset_id).exists())
        for key in keys:
            self.assertFalse(get_storage().exists(key))

    def test_replace_image_swaps_asset_keeping_row_and_primary(self):
        product = self.create_product()
        image_id = self.upload(product, is_primary=True, alt_text="Original").data["id"]
        image = ProductImage.objects.get(pk=image_id)
        old_asset_id = image.asset_id
        old_keys = [variant["key"] for variant in image.asset.variants.values()]
        before = self.client.get(
            f"/api/inventory/products/{product.pk}/images/{image_id}/file/"
        ).content
        new_payload = _png_bytes(320, 200, (200, 10, 10))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/inventory/products/{product.pk}/images/{image_id}/replace/",
                {
                    "image": SimpleUploadedFile("nueva.png", new_payload, content_type="image/png"),
                    "alt_text": "Reemplazo",
                },
                format="multipart",
            )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["id"], image_id)
        self.assertTrue(response.data["is_primary"])
        image.refresh_from_db()
        self.assertNotEqual(image.asset_id, old_asset_id)
        self.assertEqual(image.alt_text, "Reemplazo")
        self.assertFalse(MediaAsset.objects.filter(pk=old_asset_id).exists())
        for key in old_keys:
            self.assertFalse(get_storage().exists(key))
        after = self.client.get(
            f"/api/inventory/products/{product.pk}/images/{image_id}/file/"
        ).content
        self.assertNotEqual(before, after)
        self.assertTrue(after.startswith(b"RIFF"))

    @override_settings(
        MEDIA_PRIVATE_BASE_URL="https://media.nuvvi.test",
        MEDIA_SIGNING_SECRET="test-signing",
        MEDIA_URL_TTL_SECONDS=300,
        MEDIA_URL_MAX_TTL_SECONDS=300,
    )
    def test_signed_urls_are_exposed_and_file_redirects_to_cdn(self):
        product = self.create_product()
        image_id = self.upload(product, is_primary=True).data["id"]
        detail = self.client.get(f"/api/inventory/products/{product.pk}/")
        image = detail.data["images"][0]
        self.assertIn("urls", image)
        self.assertIn("full", image["urls"])
        self.assertTrue(image["urls"]["full"]["url"].startswith("https://media.nuvvi.test/"))
        self.assertGreater(image["urls"]["full"]["expires_at"], 0)

        listing = self.client.get("/api/inventory/products/")
        row = next(item for item in listing.data["results"] if item["id"] == product.pk)
        self.assertIn("thumbnail", row["primary_image_urls"])
        self.assertTrue(row["primary_image_urls"]["thumbnail"]["url"].startswith("https://media.nuvvi.test/"))

        url_response = self.client.get(
            f"/api/inventory/products/{product.pk}/images/{image_id}/url/?variant=medium"
        )
        self.assertEqual(url_response.status_code, 200)
        self.assertEqual(url_response.data["variant"], "medium")
        self.assertTrue(url_response.data["url"].startswith("https://media.nuvvi.test/"))

        file_response = self.client.get(
            f"/api/inventory/products/{product.pk}/images/{image_id}/file/?variant=thumbnail"
        )
        self.assertEqual(file_response.status_code, 302)
        self.assertTrue(file_response["Location"].startswith("https://media.nuvvi.test/"))
        self.assertIn("private", file_response["Cache-Control"])

    def test_delete_foreign_image_is_not_allowed(self):
        product = self.create_product()
        other_product = self.create_product(name="Otra")
        image_id = self.upload(product).data["id"]
        response = self.client.delete(
            f"/api/inventory/products/{other_product.pk}/images/{image_id}/"
        )
        self.assertEqual(response.status_code, 404)
        self.assertTrue(ProductImage.objects.filter(pk=image_id).exists())

    def test_image_upload_audit_failure_rolls_back(self):
        product = self.create_product()
        with patch("apps.inventory.views.write_audit_log", return_value=None):
            response = self.upload(product)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(ProductImage.objects.filter(product=product).count(), 0)
        self.assertEqual(MediaAsset.objects.count(), 0)
        self.assertFalse(MemoryStorage._objects)


class ProductStockPolicyTests(ProductTestBase):
    def test_policy_is_created_and_updated(self):
        product = self.create_product(
            stock_policy={
                "min_stock": "5", "max_stock": "50", "reorder_point": "10",
                "preferred_warehouse": self.warehouse.pk, "preferred_location": self.location.pk,
            }
        )
        policy = product.stock_policy
        self.assertEqual(policy.min_stock, Decimal("5.000"))
        self.assertEqual(policy.max_stock, Decimal("50.000"))
        self.assertEqual(policy.reorder_point, Decimal("10.000"))
        self.assertEqual(policy.preferred_location_id, self.location.pk)
        self.assertFalse(policy.control_lots)

        response = self.client.patch(
            f"/api/inventory/products/{product.pk}/",
            {"stock_policy": {"min_stock": "7", "max_stock": "60"}},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        product.refresh_from_db()
        self.assertEqual(product.stock_policy.min_stock, Decimal("7.000"))

    def test_lot_serial_and_expiry_controls_are_rejected(self):
        for field in ("control_lots", "control_serial_numbers", "control_expiry"):
            response = self.client.post(
                "/api/inventory/products/",
                self.payload(name=f"Producto {field}", stock_policy={field: True}),
                format="json",
            )
            self.assertEqual(response.status_code, 400, field)
            self.assertIn("stock_policy", response.data)

    def test_min_greater_than_max_is_rejected(self):
        response = self.client.post(
            "/api/inventory/products/",
            self.payload(stock_policy={"min_stock": "20", "max_stock": "10"}),
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("stock_policy", response.data)

    def test_policy_rejects_foreign_warehouse(self):
        other = _create_company(name="Otra", nit="444")
        foreign = Warehouse.objects.create(company=other, code="X", name="Ajena")
        response = self.client.post(
            "/api/inventory/products/",
            self.payload(stock_policy={"preferred_warehouse": foreign.pk}),
            format="json",
        )
        self.assertEqual(response.status_code, 400)


class ProductHistoryTests(ProductTestBase):
    def test_creation_records_history_for_each_variant(self):
        product = self.create_variant_product()
        self.assertEqual(ProductPriceHistory.objects.filter(product=product).count(), 4)
        entry = ProductPriceHistory.objects.filter(product=product).first()
        self.assertEqual(entry.reason, "creacion")
        self.assertEqual(len(entry.taxes_snapshot), 0)
        self.assertEqual(entry.changed_by, self.user)

    def test_price_update_records_history_with_taxes_snapshot(self):
        product = self.create_product()
        variant = product.variants.get()
        response = self.client.patch(
            f"/api/inventory/products/{product.pk}/",
            {"variants": [{"id": variant.pk, "sku": variant.sku, "cost": "100000",
                           "price_mode": "direct", "price_value": "150000"}]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        history = ProductPriceHistory.objects.filter(product=product).order_by("-id").first()
        self.assertEqual(history.reason, "precios_actualizados")
        self.assertEqual(history.base_price, Decimal("150000.0000"))
        self.assertEqual(history.taxes_snapshot[0]["tax_id"], "1")
        self.assertEqual(history.taxes_snapshot[0]["rate"], "19.0000")

    def test_price_history_endpoint_hides_costs(self):
        product = self.create_product()
        owner_response = self.client.get(f"/api/inventory/products/{product.pk}/price-history/")
        self.assertEqual(owner_response.status_code, 200)
        self.assertGreaterEqual(owner_response.data["count"], 1)
        self.assertIsNotNone(owner_response.data["results"][0]["cost"])

        cashier = self.client_for(self.add_member(TenantUser.Role.CASHIER))
        response = cashier.get(f"/api/inventory/products/{product.pk}/price-history/")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data["results"][0]["cost"])
        self.assertIsNone(response.data["results"][0]["margin_percent"])
        self.assertIsNotNone(response.data["results"][0]["final_price"])


class ProductMatiasAdapterTests(ProductTestBase):
    def test_line_payload_matches_documented_fields(self):
        product = self.create_product(model_name="Slim fit")
        variant = product.variants.get()
        payload = build_matias_line_payload(variant, quantity=2)
        self.assertEqual(payload["code"], variant.sku)
        self.assertIn("Camiseta", payload["description"])
        self.assertEqual(payload["quantity_units_id"], "94")
        self.assertEqual(payload["type_item_identifications_id"], "4")
        self.assertEqual(payload["price_amount"], "130000.00")
        self.assertEqual(payload["line_extension_amount"], "260000.00")
        self.assertEqual(payload["invoiced_quantity"], "2")
        self.assertEqual(payload["base_quantity"], "2")
        self.assertEqual(payload["brand_name"], "Nuvvi")
        self.assertEqual(payload["model_name"], "Slim fit")
        self.assertEqual(payload["tax_totals"][0]["tax_id"], "1")
        self.assertEqual(payload["tax_totals"][0]["code"], "")
        self.assertEqual(payload["tax_totals"][0]["percent"], "19.00")
        self.assertEqual(payload["tax_totals"][0]["taxable_amount"], "260000.00")
        self.assertEqual(payload["tax_totals"][0]["tax_amount"], "49400.00")

    def test_line_payload_uses_settings_defaults_and_variant_labels(self):
        product = self.create_product(unit=None, identification_standard_id="")
        self.settings.default_unit = self.unit
        self.settings.default_identification_standard_id = "4"
        self.settings.save()
        variant = product.variants.get()
        payload = build_matias_line_payload(variant, quantity="1.5")
        self.assertEqual(payload["quantity_units_id"], "94")
        self.assertEqual(payload["type_item_identifications_id"], "4")
        self.assertEqual(payload["invoiced_quantity"], "1.5")
        self.assertEqual(payload["line_extension_amount"], "195000.00")

    def test_line_payload_requires_unit(self):
        product = self.create_product(unit=None)
        variant = product.variants.get()
        from rest_framework.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            build_matias_line_payload(variant)

    def test_line_payload_fixed_tax(self):
        product = self.create_product(
            taxes=[{"tax_id": "18", "rate": "0", "fixed_amount": "500"}]
        )
        payload = build_matias_line_payload(product.variants.get(), quantity=3)
        self.assertEqual(payload["tax_totals"][0]["percent"], "0.00")
        self.assertEqual(payload["tax_totals"][0]["taxable_amount"], "0.00")
        self.assertEqual(payload["tax_totals"][0]["tax_amount"], "1500.00")


class ProductStatsFilterTests(ProductTestBase):
    def test_stats(self):
        self.create_product()
        self.create_product(name="Pantalón")
        inactive = self.create_product(name="Inactivo")
        inactive.is_active = False
        inactive.save(update_fields=["is_active", "updated_at"])
        self.create_variant_product()
        response = self.client.get("/api/inventory/products/stats/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["active"], 3)
        self.assertEqual(response.data["inactive"], 1)
        self.assertEqual(response.data["variant_products"], 1)
        self.assertEqual(response.data["sku_count"], 7)

    def test_filters_and_search(self):
        first = self.create_product()
        first_variant = first.variants.get()
        self.create_variant_product()
        response = self.client.get("/api/inventory/products/", {"product_type": "variant"})
        self.assertEqual(response.data["count"], 1)
        response = self.client.get("/api/inventory/products/", {"has_variants": "false"})
        self.assertEqual(response.data["count"], 1)
        response = self.client.get("/api/inventory/products/", {"search": first_variant.sku})
        self.assertEqual(response.data["count"], 1)
        response = self.client.get("/api/inventory/products/", {"category": self.category.pk})
        self.assertEqual(response.data["count"], 2)
        response = self.client.get("/api/inventory/products/", {"brand": self.brand.pk})
        self.assertEqual(response.data["count"], 2)
        response = self.client.get("/api/inventory/products/", {"unit": self.unit.pk})
        self.assertEqual(response.data["count"], 2)
        response = self.client.get("/api/inventory/products/", {"is_active": "true"})
        self.assertEqual(response.data["count"], 2)
        response = self.client.get("/api/inventory/products/", {"ordering": "-final_price"})
        self.assertEqual(response.status_code, 200)
        response = self.client.get("/api/inventory/products/", {"ordering": "desconocido"})
        self.assertEqual(response.status_code, 400)

    def test_list_shape(self):
        product = self.create_product()
        response = self.client.get("/api/inventory/products/")
        self.assertEqual(response.status_code, 200)
        row = response.data["results"][0]
        for field in (
            "id", "name", "sku", "category_name", "brand_name", "unit_name", "product_type",
            "has_variants", "variant_count", "cost", "base_price", "final_price",
            "margin_percent", "is_active", "primary_image_id", "updated_at",
        ):
            self.assertIn(field, row)

    def test_pagination_defaults(self):
        for index in range(23):
            self.create_product(name=f"Producto {index:02d}")
        response = self.client.get("/api/inventory/products/")
        self.assertEqual(response.data["count"], 23)
        self.assertEqual(len(response.data["results"]), 20)
        response = self.client.get("/api/inventory/products/", {"page_size": 1000})
        self.assertEqual(len(response.data["results"]), 23)


class ProductToggleDuplicateTests(ProductTestBase):
    def test_toggle_active(self):
        product = self.create_product()
        response = self.client.post(f"/api/inventory/products/{product.pk}/toggle-active/")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data["is_active"])
        product.refresh_from_db()
        self.assertFalse(product.is_active)
        response = self.client.post(f"/api/inventory/products/{product.pk}/toggle-active/")
        self.assertTrue(response.data["is_active"])

    def test_duplicate_copies_data_with_new_credentials(self):
        product = self.create_variant_product(
            taxes=[{"tax_id": "1", "rate": "19.0000", "fixed_amount": "0"}],
            stock_policy={"min_stock": "4"},
        )
        original_skus = set(product.variants.values_list("sku", flat=True))
        product.variants.filter(pk=product.variants.first().pk).update(barcode="ABC-1234")
        response = self.client.post(f"/api/inventory/products/{product.pk}/duplicate/")
        self.assertEqual(response.status_code, 201, response.data)
        clone = Product.objects.get(pk=response.data["id"])
        self.assertFalse(clone.is_active)
        self.assertIn("copia", clone.name)
        self.assertEqual(clone.attribute_usages.count(), product.attribute_usages.count())
        self.assertEqual(clone.taxes.count(), product.taxes.count())
        self.assertEqual(clone.variants.count(), product.variants.count())
        self.assertEqual(clone.stock_policy.min_stock, product.stock_policy.min_stock)
        new_skus = set(clone.variants.values_list("sku", flat=True))
        self.assertTrue(new_skus.isdisjoint(original_skus))
        self.assertFalse(clone.variants.exclude(barcode="").exists())
        self.assertEqual(ProductPriceHistory.objects.filter(product=clone).count(), 4)

    def test_duplicate_requires_write_role(self):
        product = self.create_product()
        readonly = self.client_for(self.add_member(TenantUser.Role.READONLY))
        self.assertEqual(readonly.post(f"/api/inventory/products/{product.pk}/duplicate/").status_code, 403)


class ProductAvailabilityTests(ProductTestBase):
    def test_validate_sku_and_barcode(self):
        product = self.create_product(
            variants=[{"sku": "", "barcode": "ABC-1234", "cost": "1",
                       "price_mode": "direct", "price_value": "2"}]
        )
        variant = product.variants.get()
        response = self.client.get(
            "/api/inventory/products/validate/",
            {"field": "sku", "value": variant.sku.lower()},
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["available"])
        self.assertEqual(response.data["normalized"], variant.sku)
        self.assertIsNotNone(response.data["detail"])
        response = self.client.get(
            "/api/inventory/products/validate/",
            {"field": "sku", "value": variant.sku, "exclude": variant.pk},
        )
        self.assertTrue(response.data["available"])
        response = self.client.get(
            "/api/inventory/products/validate/", {"field": "sku", "value": "-malo"}
        )
        self.assertFalse(response.data["available"])
        response = self.client.get(
            "/api/inventory/products/validate/", {"field": "barcode", "value": "abc-1234"}
        )
        self.assertFalse(response.data["available"])
        response = self.client.get(
            "/api/inventory/products/validate/", {"field": "barcode", "value": "ZZZ-9999"}
        )
        self.assertTrue(response.data["available"])

    def test_validate_rejects_foreign_exclude_and_bad_field(self):
        other = _create_company(name="Otra", nit="555")
        foreign_product = Product.objects.create(company=other, name="Ajena")
        foreign_variant = ProductVariant.objects.create(
            company=other, product=foreign_product, sku="OTRA-1", combination_key="", is_default=True,
        )
        response = self.client.get(
            "/api/inventory/products/validate/",
            {"field": "sku", "value": "X", "exclude": foreign_variant.pk},
        )
        self.assertEqual(response.status_code, 400)
        response = self.client.get(
            "/api/inventory/products/validate/", {"field": "nombre", "value": "X"}
        )
        self.assertEqual(response.status_code, 400)


@override_settings(MIDDLEWARE=[])
class ProductConcurrencyTests(TransactionTestCase):
    """Solo tiene sentido en MySQL: el bloqueo de fila no existe en SQLite."""

    def setUp(self):
        if connection.vendor != "mysql":
            self.skipTest("Requiere MySQL para probar serialización por fila.")
        self.user = User.objects.create_user(email="parallel-owner@example.com", password="secret", full_name="Owner")
        self.tenant = Tenant.objects.create(name="Tenant concurrencia")
        self.company = _create_company(tenant=self.tenant, owner_user=self.user, name="Concurrente", nit="777")
        self.category = ProductCategory.objects.create(company=self.company, name="Ropa")
        self.unit = InventoryUnit.objects.create(company=self.company, matias_unit_id="94", name="Unidad")
        InventorySettings.objects.create(
            company=self.company, auto_generate_sku=True, sku_prefix="PAR", sku_next_number=1
        )

    def _payload(self, sku=""):
        return {
            "name": "Producto paralelo",
            "category": self.category.pk,
            "unit": self.unit.pk,
            "product_type": "simple",
            "tax_behavior": "exempt",
            "taxes": [],
            "variants": [{"sku": sku, "cost": "1", "price_mode": "direct", "price_value": "2"}],
        }

    def _run_parallel(self, operation, count=2):
        barrier, outcomes = Barrier(count), Queue()

        def run():
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(self.user)
                barrier.wait(timeout=10)
                outcomes.put(operation(client))
            except Exception as exc:  # pragma: no cover
                outcomes.put(exc)
            finally:
                close_old_connections()

        threads = [Thread(target=run) for _ in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
            self.assertFalse(thread.is_alive())
        return [outcomes.get_nowait() for _ in range(count)]

    def test_concurrent_auto_sku_generation_has_no_duplicates(self):
        responses = self._run_parallel(
            lambda client: client.post("/api/inventory/products/", self._payload(), format="json")
        )
        statuses = [response.status_code for response in responses]
        self.assertEqual(sorted(statuses), [201, 201])
        skus = list(ProductVariant.objects.filter(company=self.company).values_list("sku", flat=True))
        self.assertEqual(len(skus), 2)
        self.assertEqual(len(set(skus)), 2)
        self.assertEqual(sorted(skus), ["PAR-000001", "PAR-000002"])

    def test_concurrent_manual_same_sku_is_rejected_once(self):
        responses = self._run_parallel(
            lambda client: client.post(
                "/api/inventory/products/", self._payload(sku="MANUAL-1"), format="json"
            )
        )
        self.assertEqual(sorted(response.status_code for response in responses), [201, 400])
        self.assertEqual(
            ProductVariant.objects.filter(company=self.company, sku="MANUAL-1").count(), 1
        )


@override_settings(MIDDLEWARE=[])
class ProductDatabaseIntegrityTests(TransactionTestCase):
    """La migración 0006 debe rechazar duplicados y referencias cruzadas sin ORM."""

    def setUp(self):
        if connection.vendor != "mysql":
            self.skipTest("La integridad de 0006 solo aplica a MySQL.")
        self.company_a = _create_company(name="Integridad A", nit="A100")
        self.company_b = _create_company(name="Integridad B", nit="B100")
        self.category_a = ProductCategory.objects.create(company=self.company_a, name="Cat A")
        self.category_b = ProductCategory.objects.create(company=self.company_b, name="Cat B")
        self.product_a = Product.objects.create(company=self.company_a, name="Producto A")
        self.product_b = Product.objects.create(company=self.company_b, name="Producto B")

    def _variant(self, product, **overrides):
        values = {
            "company": product.company,
            "product": product,
            "sku": f"SKU-{uuid4().hex[:8]}",
            "combination_key": uuid4().hex[:8],
            "is_default": True,
        }
        values.update(overrides)
        return ProductVariant(**values)

    def test_cross_company_category_is_rejected_by_database(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Product.objects.bulk_create(
                [Product(company=self.company_a, name="Cruzado", category=self.category_b)]
            )

    def test_cross_company_variant_is_rejected_by_database(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductVariant.objects.bulk_create(
                [self._variant(self.product_a, company=self.company_b)]
            )

    def test_duplicate_default_variant_is_rejected_by_database(self):
        ProductVariant.objects.bulk_create([self._variant(self.product_a)])
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductVariant.objects.bulk_create([self._variant(self.product_a)])

    def test_duplicate_non_empty_barcode_is_rejected_but_empty_repeats(self):
        ProductVariant.objects.bulk_create([self._variant(self.product_a, barcode="DUP-1234")])
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductVariant.objects.bulk_create(
                [self._variant(self.product_a, is_default=False, barcode="DUP-1234")]
            )
        ProductVariant.objects.bulk_create(
            [
                self._variant(self.product_a, is_default=False, barcode=""),
                self._variant(self.product_a, is_default=False, barcode=""),
            ]
        )
        self.assertEqual(
            ProductVariant.objects.filter(product=self.product_a, barcode="").count(), 2
        )

    def test_duplicate_primary_image_is_rejected_by_database(self):
        ProductImage.objects.bulk_create(
            [
                ProductImage(
                    company=self.company_a, product=self.product_a,
                    image="products/a/1/a.webp", is_primary=True,
                )
            ]
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductImage.objects.bulk_create(
                [
                    ProductImage(
                        company=self.company_a, product=self.product_a,
                        image="products/a/1/b.webp", is_primary=True,
                    )
                ]
            )

    def test_cross_company_tax_history_and_policy_are_rejected(self):
        variant_a = self._variant(self.product_a)
        variant_b = self._variant(self.product_b)
        ProductVariant.objects.bulk_create([variant_a, variant_b])
        variant_a = ProductVariant.objects.get(product=self.product_a)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductTax.objects.bulk_create(
                [
                    ProductTax(
                        company=self.company_b, product=self.product_a,
                        tax_id="1", name="IVA", rate="19", fixed_amount="0",
                    )
                ]
            )
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductPriceHistory.objects.bulk_create(
                [
                    ProductPriceHistory(
                        company=self.company_b, product=self.product_b, variant=variant_a,
                        cost="1", base_price="1", final_price="1", price_mode="direct",
                    )
                ]
            )
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductStockPolicy.objects.bulk_create(
                [ProductStockPolicy(company=self.company_b, product=self.product_a)]
            )


class InitialStockProductCreationTests(ProductTestBase):
    def test_create_product_with_initial_stock_creates_confirmed_entry(self):
        response = self.client.post(
            "/api/inventory/products/",
            self.payload(
                name="CAMISA POLO",
                initial_stock=15,
                stock_policy={
                    "min_stock": "0",
                    "reorder_point": "5",
                    "preferred_warehouse": self.warehouse.pk,
                    "preferred_location": self.location.pk,
                },
            ),
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["total_stock"], "15.000")
        product = Product.objects.get(pk=response.data["id"])
        variant = product.variants.get()
        balance = StockBalance.objects.get(
            company=self.company, variant=variant, location=self.location
        )
        self.assertEqual(balance.quantity, Decimal("15.000"))
        movement = StockMovement.objects.get(company=self.company, lines__variant=variant)
        self.assertEqual(movement.movement_type, StockMovement.IN)
        self.assertEqual(movement.status, StockMovement.CONFIRMED)

    def test_create_product_with_initial_stock_requires_preferred_location(self):
        response = self.client.post(
            "/api/inventory/products/",
            self.payload(
                name="CAMISA SIN UBICACION",
                initial_stock=10,
                stock_policy={"min_stock": "0", "reorder_point": "2"},
            ),
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Product.objects.filter(company=self.company, name="CAMISA SIN UBICACION").exists())

    def test_create_product_rejects_decimal_initial_stock(self):
        response = self.client.post(
            "/api/inventory/products/",
            self.payload(
                name="CAMISA DECIMAL",
                initial_stock="10.5",
                stock_policy={
                    "min_stock": "0",
                    "preferred_warehouse": self.warehouse.pk,
                    "preferred_location": self.location.pk,
                },
            ),
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Product.objects.filter(company=self.company, name="CAMISA DECIMAL").exists())
