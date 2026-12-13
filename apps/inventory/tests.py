from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError as DomainValidationError
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.db import IntegrityError, close_old_connections, connection, transaction
from threading import Barrier, Thread
from queue import Queue
from unittest import skipUnless
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.companies.models import Company
from apps.tenants.models import Tenant, TenantUser
from apps.audit.models import AuditLog
from .models import InventorySettings, InventoryUnit, ProductAttribute, ProductAttributeValue, ProductBrand, ProductCategory, StorageLocation, Warehouse
from .services import validate_hierarchy


def _create_company(*, name="Company", nit="111", tenant=None, owner_user=None):
    return Company.objects.create(
        tenant=tenant or Tenant.objects.create(name=f"Tenant {name}"),
        owner_user=owner_user,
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


@override_settings(MIDDLEWARE=[])
class InventoryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="inventory@example.com", password="secret", full_name="Owner")
        self.tenant = Tenant.objects.create(name="Tenant")
        self.company = Company.objects.create(tenant=self.tenant, owner_user=self.user, environment="production",
            legal_name="Company", nit="111", email="company@example.com", owner_first_name="A", owner_last_name="B",
            country_id="1", city_id="1", address="A", mobile="1")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    @patch("apps.inventory.services.catalogs.fetch_inventory_catalogs", return_value={"quantity_units": []})
    def test_initialization_environment_and_idempotency(self, fetch):
        for _ in range(2):
            response = self.client.post("/api/inventory/settings/initialize/", {}, format="json")
            self.assertEqual(response.status_code, 200)
        fetch.assert_called_with("production")
        self.assertEqual(Warehouse.objects.filter(company=self.company, is_default=True).count(), 1)
        self.assertIsNone(InventorySettings.objects.get(company=self.company).initialized_at)
        self.assertTrue(response.data["created"]["warnings"])

    @patch("apps.inventory.services.catalogs.fetch_inventory_catalogs", return_value={"quantity_units": []})
    def test_initialization_does_not_reactivate_disabled_warehouse(self, fetch):
        old = Warehouse.objects.create(company=self.company, code="PRINCIPAL", name="Old", is_active=False)
        response = self.client.post("/api/inventory/settings/initialize/", {}, format="json")
        self.assertEqual(response.status_code, 200)
        old.refresh_from_db()
        self.assertFalse(old.is_active)
        self.assertNotEqual(InventorySettings.objects.get(company=self.company).default_warehouse_id, old.pk)

    @patch("apps.inventory.services.catalogs.fetch_inventory_catalogs", return_value={"quantity_units": []})
    def test_initialization_does_not_reactivate_disabled_location(self, fetch):
        warehouse = Warehouse.objects.create(company=self.company, code="MAIN", name="Main", is_default=True)
        old = StorageLocation.objects.create(company=self.company, warehouse=warehouse, code="PRINCIPAL",
                                             name="Old", is_active=False)
        response = self.client.post("/api/inventory/settings/initialize/", {}, format="json")
        self.assertEqual(response.status_code, 200)
        old.refresh_from_db()
        self.assertFalse(old.is_active)
        self.assertTrue(StorageLocation.objects.filter(company=self.company, warehouse=warehouse,
                                                       is_default=True, is_active=True).exists())

    def test_search_and_pagination(self):
        for i in range(23):
            ProductBrand.objects.create(company=self.company, name=f"Marca {i:02d}")
        response = self.client.get("/api/inventory/brands/", {"search": "Marca", "page_size": 10})
        self.assertEqual(response.data["count"], 23)
        self.assertEqual(len(response.data["results"]), 10)
        self.assertIsNotNone(response.data["next"])

    def test_hierarchy_subtree_depth(self):
        root = ProductCategory.objects.create(company=self.company, name="root")
        child = ProductCategory.objects.create(company=self.company, name="child", parent=root)
        ProductCategory.objects.create(company=self.company, name="leaf", parent=child)
        parent = ProductCategory.objects.create(company=self.company, name="another")
        parent = ProductCategory.objects.create(company=self.company, name="other child", parent=parent)
        parent = ProductCategory.objects.create(company=self.company, name="third", parent=parent)
        with self.assertRaises(DomainValidationError):
            validate_hierarchy(root, parent, max_depth=5, label="categoría")

    def test_domain_layer_rejects_cross_company_references(self):
        foreign = _create_company(name="Foreign", nit="444")
        foreign_category = ProductCategory.objects.create(company=foreign, name="Other root")
        with self.assertRaises(DomainValidationError):
            ProductCategory.objects.create(company=self.company, parent=foreign_category, name="Nested")
        foreign_warehouse = Warehouse.objects.create(company=foreign, code="FOREIGN", name="Foreign")
        with self.assertRaises(DomainValidationError):
            StorageLocation.objects.create(company=self.company, warehouse=foreign_warehouse, code="P", name="P")
        own_warehouse = Warehouse.objects.create(company=self.company, code="OWN", name="Own")
        foreign_location = StorageLocation.objects.create(
            company=foreign, warehouse=foreign_warehouse, code="F", name="F"
        )
        with self.assertRaises(DomainValidationError):
            StorageLocation.objects.create(
                company=self.company, warehouse=own_warehouse, code="C", name="C", parent=foreign_location
            )
        settings = InventorySettings.objects.create(company=self.company)
        settings.default_warehouse = foreign_warehouse
        with self.assertRaises(DomainValidationError):
            settings.save()

    def test_domain_layer_requires_parent_in_same_warehouse_and_prevents_cycles(self):
        warehouse = Warehouse.objects.create(company=self.company, code="A", name="A")
        other_warehouse = Warehouse.objects.create(company=self.company, code="B", name="B")
        parent_location = StorageLocation.objects.create(
            company=self.company, warehouse=warehouse, code="Z", name="Zona"
        )
        with self.assertRaises(DomainValidationError):
            StorageLocation.objects.create(
                company=self.company, warehouse=other_warehouse, code="P", name="Posición", parent=parent_location
            )
        root = ProductCategory.objects.create(company=self.company, name="Raíz")
        child = ProductCategory.objects.create(company=self.company, parent=root, name="Hija")
        root.parent = child
        with self.assertRaises(DomainValidationError):
            root.save()

    def test_warehouse_creation_keeps_a_usable_default_location(self):
        existing = Warehouse.objects.create(company=self.company, code="W1", name="W1")
        StorageLocation.objects.create(
            company=self.company, warehouse=existing, code="PRINCIPAL", name="Antigua", is_active=False
        )
        response = self.client.post("/api/inventory/warehouses/", {"code": "W2", "name": "Nuevo"}, format="json")
        self.assertEqual(response.status_code, 201)
        new_warehouse = Warehouse.objects.get(company=self.company, code="W2")
        location = StorageLocation.objects.get(warehouse=new_warehouse, is_default=True)
        self.assertTrue(location.is_active)

    def test_deactivation_blockers_protect_related_records(self):
        warehouse = Warehouse.objects.create(company=self.company, code="MAIN", name="Principal", is_default=True)
        location = StorageLocation.objects.create(
            company=self.company, warehouse=warehouse, code="A", name="A", is_default=True
        )
        self.assertEqual(self.client.post(f"/api/inventory/warehouses/{warehouse.pk}/toggle-active/").status_code, 400)
        warehouse.refresh_from_db()
        self.assertTrue(warehouse.is_active)
        root = ProductCategory.objects.create(company=self.company, name="Raíz")
        ProductCategory.objects.create(company=self.company, name="Hija", parent=root)
        self.assertEqual(self.client.post(f"/api/inventory/categories/{root.pk}/toggle-active/").status_code, 400)
        self.assertEqual(self.client.post(f"/api/inventory/locations/{location.pk}/toggle-active/").status_code, 400)
        unit = InventoryUnit.objects.create(company=self.company, matias_unit_id="1", name="Unidad", is_default=True)
        self.assertEqual(self.client.post(f"/api/inventory/units/{unit.pk}/toggle-active/").status_code, 400)
        unit.is_active = False
        with self.assertRaises(DomainValidationError):
            unit.save()

    def test_domain_layer_requires_active_parents_and_defaults(self):
        inactive = ProductCategory.objects.create(company=self.company, name="Inactiva", is_active=False)
        with self.assertRaises(DomainValidationError):
            ProductCategory.objects.create(company=self.company, name="Hija", parent=inactive)
        warehouse = Warehouse.objects.create(company=self.company, code="W", name="W", is_active=False)
        with self.assertRaises(DomainValidationError):
            StorageLocation.objects.create(company=self.company, warehouse=warehouse, code="A", name="A")
        settings = InventorySettings.objects.create(company=self.company)
        settings.default_warehouse = warehouse
        with self.assertRaises(DomainValidationError):
            settings.save()

    def test_api_reports_hierarchy_cycle_as_validation_error(self):
        root = ProductCategory.objects.create(company=self.company, name="Raíz")
        child = ProductCategory.objects.create(company=self.company, name="Hija", parent=root)
        response = self.client.patch(f"/api/inventory/categories/{root.pk}/", {"parent": child.pk}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("parent", response.data)

    def test_location_duplicate_code_message_is_domain_specific(self):
        warehouse = Warehouse.objects.create(company=self.company, code="W", name="W")
        StorageLocation.objects.create(company=self.company, warehouse=warehouse, code="A", name="A")
        response = self.client.post(
            "/api/inventory/locations/",
            {"warehouse": warehouse.pk, "code": "A", "name": "Otra"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Ya existe una ubicación con este código", str(response.data["code"]))

    def test_availability_endpoint_scopes_by_company_and_parent(self):
        url = "/api/inventory/validate/"
        brand = ProductBrand.objects.create(company=self.company, name="Marca")
        response = self.client.get(
            url, {"resource": "brands", "field": "name", "value": "marca", "company_id": self.company.pk}
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data["available"])
        response = self.client.get(
            url,
            {
                "resource": "brands",
                "field": "name",
                "value": "Marca",
                "exclude": brand.pk,
                "company_id": self.company.pk,
            },
        )
        self.assertTrue(response.data["available"])
        other = _create_company(name="Otra", nit="555")
        ProductBrand.objects.create(company=other, name="Compartida")
        response = self.client.get(
            url,
            {"resource": "brands", "field": "name", "value": "Compartida", "company_id": self.company.pk},
        )
        self.assertTrue(response.data["available"])

        root = ProductCategory.objects.create(company=self.company, name="Raíz")
        ProductCategory.objects.create(company=self.company, parent=root, name="Hija")
        response = self.client.get(
            url,
            {
                "resource": "categories",
                "field": "name",
                "value": "hija",
                "parent": root.pk,
                "company_id": self.company.pk,
            },
        )
        self.assertFalse(response.data["available"])
        other_root = ProductCategory.objects.create(company=self.company, name="Otra raíz")
        response = self.client.get(
            url,
            {
                "resource": "categories",
                "field": "name",
                "value": "Hija",
                "parent": other_root.pk,
                "company_id": self.company.pk,
            },
        )
        self.assertTrue(response.data["available"])

        warehouse = Warehouse.objects.create(company=self.company, code="BOD-01", name="Bodega")
        StorageLocation.objects.create(company=self.company, warehouse=warehouse, code="POS-1", name="Posición")
        response = self.client.get(
            url,
            {
                "resource": "warehouses",
                "field": "code",
                "value": "bod 01",
                "company_id": self.company.pk,
            },
        )
        self.assertFalse(response.data["available"])
        self.assertEqual(response.data["normalized"], "BOD-01")
        response = self.client.get(
            url,
            {
                "resource": "locations",
                "field": "code",
                "value": "pos 1",
                "warehouse": warehouse.pk,
                "company_id": self.company.pk,
            },
        )
        self.assertFalse(response.data["available"])

        ProductAttribute.objects.create(company=self.company, name="Color", code="color")
        response = self.client.get(
            url,
            {"resource": "attributes", "field": "code", "value": "Color", "company_id": self.company.pk},
        )
        self.assertFalse(response.data["available"])
        InventoryUnit.objects.create(company=self.company, matias_unit_id="94", name="Unidad")
        response = self.client.get(
            url,
            {
                "resource": "units",
                "field": "matias_unit_id",
                "value": "94",
                "company_id": self.company.pk,
            },
        )
        self.assertFalse(response.data["available"])

    def test_availability_endpoint_rejects_foreign_scope_and_invalid_payloads(self):
        url = "/api/inventory/validate/"
        other = _create_company(name="Ajena", nit="666")
        foreign_category = ProductCategory.objects.create(company=other, name="Ajena")
        response = self.client.get(
            url,
            {
                "resource": "categories",
                "field": "name",
                "value": "Nueva",
                "parent": foreign_category.pk,
                "company_id": self.company.pk,
            },
        )
        self.assertEqual(response.status_code, 400)
        response = self.client.get(
            url, {"resource": "products", "field": "name", "value": "X", "company_id": self.company.pk}
        )
        self.assertEqual(response.status_code, 400)
        response = self.client.get(
            url, {"resource": "brands", "field": "name", "value": "", "company_id": self.company.pk}
        )
        self.assertEqual(response.status_code, 400)
        readonly = User.objects.create_user(email="availability@example.com", password="secret", full_name="Read")
        TenantUser.objects.create(tenant=self.tenant, user=readonly, role=TenantUser.Role.READONLY)
        self.client.force_authenticate(readonly)
        response = self.client.get(url, {"resource": "brands", "field": "name", "value": "Libre"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["available"])
        anonymous = APIClient()
        self.assertEqual(
            anonymous.get(url, {"resource": "brands", "field": "name", "value": "Libre"}).status_code, 401
        )

    def test_tenant_reference_and_read_only_role(self):
        other = Company.objects.create(tenant=Tenant.objects.create(name="Other"), legal_name="Other",
            nit="444", email="other@example.com", owner_first_name="A", owner_last_name="B",
            country_id="1", city_id="1", address="A", mobile="1")
        category = ProductCategory.objects.create(company=other, name="Other root")
        response = self.client.post("/api/inventory/categories/", {"name": "Nested", "parent": category.pk}, format="json")
        self.assertEqual(response.status_code, 400)
        reader = User.objects.create_user(email="reader@example.com", password="secret", full_name="Reader")
        TenantUser.objects.create(tenant=self.tenant, user=reader, role=TenantUser.Role.READONLY)
        self.client.force_authenticate(reader)
        self.assertEqual(self.client.post("/api/inventory/brands/", {"name": "Brand"}, format="json").status_code, 403)
        self.assertEqual(self.client.get("/api/inventory/brands/").status_code, 200)

    def test_default_switch_and_cross_tenant_settings(self):
        first = Warehouse.objects.create(company=self.company, code="A", name="First", is_default=True)
        second = Warehouse.objects.create(company=self.company, code="B", name="Second")
        foreign_company = Company.objects.create(tenant=Tenant.objects.create(name="Other"), legal_name="Other",
            nit="444", email="other@example.com", owner_first_name="A", owner_last_name="B",
            country_id="1", city_id="1", address="A", mobile="1")
        foreign = Warehouse.objects.create(company=foreign_company, code="C", name="Foreign")
        self.assertEqual(self.client.patch("/api/inventory/settings/", {"default_warehouse": foreign.pk}, format="json").status_code, 400)
        self.assertEqual(self.client.post(f"/api/inventory/warehouses/{second.pk}/set-default/").status_code, 200)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertFalse(first.is_default)
        self.assertTrue(second.is_default)

    def test_duplicate_root_category_case_insensitive(self):
        ProductCategory.objects.create(company=self.company, name="Category")
        response = self.client.post("/api/inventory/categories/", {"name": "category"}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_audit_failure_rolls_back_mutation_and_initialization(self):
        with patch("apps.inventory.views.write_audit_log", return_value=None):
            response = self.client.post("/api/inventory/brands/", {"name": "Rollback"}, format="json")
            self.assertEqual(response.status_code, 503)
            self.assertFalse(ProductBrand.objects.filter(company=self.company, name="Rollback").exists())
            with patch("apps.inventory.services.catalogs.fetch_inventory_catalogs", return_value={"quantity_units": []}):
                response = self.client.post("/api/inventory/settings/initialize/", {}, format="json")
            self.assertEqual(response.status_code, 503)
            self.assertFalse(InventorySettings.objects.filter(company=self.company).exists())
            self.assertFalse(Warehouse.objects.filter(company=self.company).exists())

    def test_settings_read_does_not_create_row(self):
        self.assertEqual(self.client.get("/api/inventory/settings/").status_code, 200)
        self.assertFalse(InventorySettings.objects.filter(company=self.company).exists())

    def test_audit_records_selected_company_and_entity(self):
        response = self.client.post("/api/inventory/brands/", {"name": "Audited"}, format="json")
        self.assertEqual(response.status_code, 201)
        log = AuditLog.objects.get(action="inventario_creado")
        self.assertEqual(log.tenant_id, self.tenant.pk)
        self.assertEqual(log.entity_id, response.data["id"])
        self.assertEqual(log.metadata["company_id"], str(self.company.pk))

    def test_same_tenant_companies_are_isolated(self):
        other = Company.objects.create(tenant=self.tenant, owner_user=self.user, environment="sandbox",
            legal_name="Other company", nit="222", email="other@example.com", owner_first_name="A", owner_last_name="B",
            country_id="1", city_id="1", address="A", mobile="1")
        brand = ProductBrand.objects.create(company=self.company, name="Shared")
        self.assertEqual(self.client.get("/api/inventory/brands/").status_code, 400)
        response = self.client.get("/api/inventory/brands/", {"company_id": str(other.pk)})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 0)
        self.assertEqual(self.client.patch(f"/api/inventory/brands/{brand.pk}/?company_id={other.pk}",
                                           {"name": "No"}, format="json").status_code, 404)
        response = self.client.post(f"/api/inventory/brands/?company_id={other.pk}", {"name": "Shared"}, format="json")
        self.assertEqual(response.status_code, 201)
        category = ProductCategory.objects.create(company=self.company, name="Root")
        response = self.client.post(f"/api/inventory/categories/?company_id={other.pk}",
                                    {"name": "Child", "parent": category.pk}, format="json")
        self.assertEqual(response.status_code, 400)
        warehouse = Warehouse.objects.create(company=self.company, code="A", name="A")
        self.assertEqual(self.client.patch(f"/api/inventory/settings/?company_id={other.pk}",
                                          {"default_warehouse": warehouse.pk}, format="json").status_code, 400)
        unit = InventoryUnit.objects.create(company=self.company, matias_unit_id="1", name="Unidad")
        self.assertEqual(self.client.patch(f"/api/inventory/settings/?company_id={other.pk}",
                                          {"default_unit": unit.pk}, format="json").status_code, 400)
        self.assertEqual(self.client.post(f"/api/inventory/locations/?company_id={other.pk}",
                                         {"warehouse": warehouse.pk, "code": "P", "name": "Posición"},
                                         format="json").status_code, 400)
        attribute = ProductAttribute.objects.create(company=self.company, name="Talla", code="talla")
        value = ProductAttributeValue.objects.create(attribute=attribute, value="S")
        other_attr = ProductAttribute.objects.create(company=other, name="Talla", code="talla")
        self.assertEqual(self.client.patch(f"/api/inventory/attributes/{other_attr.pk}/?company_id={other.pk}",
                                          {"values": [{"id": value.pk, "value": "X"}]}, format="json").status_code, 400)
        self.assertEqual(self.client.patch(f"/api/inventory/settings/?company_id={other.pk}",
                                          {"sku_prefix": "OTHER"}, format="json").status_code, 200)
        self.assertEqual(self.client.get(f"/api/inventory/settings/?company_id={self.company.pk}").data["sku_prefix"], "PRD")

    @patch("apps.inventory.services.catalogs.fetch_inventory_catalogs", return_value={"quantity_units": [{"id": 1, "code": "94", "name": "Unidad"}]})
    def test_initialization_creates_separate_defaults(self, fetch):
        other = Company.objects.create(tenant=self.tenant, owner_user=self.user, environment="sandbox",
            legal_name="Other", nit="222", email="other@example.com", owner_first_name="A", owner_last_name="B",
            country_id="1", city_id="1", address="A", mobile="1")
        for company in (self.company, other):
            response = self.client.post(f"/api/inventory/settings/initialize/?company_id={company.pk}", {}, format="json")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.data["settings"]["initialized_at"])
            self.assertEqual(Warehouse.objects.filter(company=company, is_default=True).count(), 1)
        self.assertNotEqual(InventorySettings.objects.get(company=self.company).default_warehouse_id,
                            InventorySettings.objects.get(company=other).default_warehouse_id)

    @patch("apps.inventory.catalogs.fetch_inventory_catalogs", return_value={"quantity_units": [
        {"id": 1, "code": "94", "name": "Unidad"},
        {"id": 5, "code": "SET", "name": "Set de prueba"},
    ]})
    def test_enable_non_default_unit_from_representative_catalog(self, fetch):
        response = self.client.post("/api/inventory/settings/initialize/", {}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(InventoryUnit.objects.filter(company=self.company, matias_unit_id="1").exists())
        self.assertFalse(InventoryUnit.objects.filter(company=self.company, matias_unit_id="5").exists())

        response = self.client.post("/api/inventory/units/", {"matias_unit_id": "5"}, format="json")
        self.assertEqual(response.status_code, 201)
        unit = InventoryUnit.objects.get(company=self.company, matias_unit_id="5")
        self.assertEqual(unit.code, "SET")
        self.assertEqual(unit.name, "Set de prueba")

        duplicate = self.client.post("/api/inventory/units/", {"matias_unit_id": "5"}, format="json")
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn("ya está habilitada", str(duplicate.data))


@skipUnless(connection.vendor == "mysql", "Requires a disposable MySQL test database")
@skipUnlessDBFeature("has_select_for_update")
@override_settings(MIDDLEWARE=[])
class MySQLConcurrencyTests(TransactionTestCase):
    def _portal(self):
        suffix = uuid4().hex[:8]
        user = User.objects.create_user(email=f"parallel-{suffix}@example.com", password="secret", full_name="Owner")
        tenant = Tenant.objects.create(name=f"Tenant {suffix}")
        company = _create_company(name=f"Company {suffix}", nit=suffix, tenant=tenant, owner_user=user)
        return user, tenant, company

    def _run_parallel(self, user, operation, count=2):
        barrier, outcomes = Barrier(count), Queue()

        def run():
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(user)
                barrier.wait(timeout=10)
                outcomes.put(operation(client))
            except Exception as exc:  # pragma: no cover - se reporta como fallo del test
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

    def test_database_rejects_duplicate_defaults_and_category_names(self):
        tenant = Tenant.objects.create(name="Tenant")
        company = Company.objects.create(tenant=tenant, legal_name="Company", nit="333",
            email="mysql@example.com", owner_first_name="A", owner_last_name="B",
            country_id="1", city_id="1", address="A", mobile="1")
        Warehouse.objects.create(company=company, code="A", name="A", is_default=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Warehouse.objects.create(company=company, code="B", name="B", is_default=True)
        ProductCategory.objects.create(company=company, name="Root")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductCategory.objects.create(company=company, name="root")
        root = ProductCategory.objects.get(company=company, name="Root")
        ProductCategory.objects.create(company=company, parent=root, name="Child")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductCategory.objects.create(company=company, parent=root, name="child")
        ProductBrand.objects.create(company=company, name="Brand")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductBrand.objects.create(company=company, name="brand")

    def test_parallel_default_changes_are_serialized(self):
        user = User.objects.create_user(email="parallel@example.com", password="secret", full_name="Owner")
        tenant = Tenant.objects.create(name="Tenant")
        company = Company.objects.create(tenant=tenant, owner_user=user, legal_name="Company", nit="333",
            email="parallel-company@example.com", owner_first_name="A", owner_last_name="B",
            country_id="1", city_id="1", address="A", mobile="1")
        warehouses = [Warehouse.objects.create(company=company, code=code, name=code) for code in ("A", "B")]
        barrier, outcomes = Barrier(2), Queue()

        def switch(pk):
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(user)
                barrier.wait(timeout=10)
                outcomes.put(client.post(f"/api/inventory/warehouses/{pk}/set-default/").status_code)
            except Exception as exc:
                outcomes.put(exc)
            finally:
                close_old_connections()

        threads = [Thread(target=switch, args=(item.pk,)) for item in warehouses]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())
        self.assertEqual(sorted([outcomes.get_nowait(), outcomes.get_nowait()], key=str), [200, 200])
        self.assertEqual(Warehouse.objects.filter(company=company, is_default=True).count(), 1)
        self.assertEqual(InventorySettings.objects.get(company=company).default_warehouse_id,
                         Warehouse.objects.get(company=company, is_default=True).pk)

    @patch("apps.inventory.services.catalogs.fetch_inventory_catalogs",
           return_value={"quantity_units": [{"id": 1, "code": "94", "name": "Unidad"}]})
    def test_parallel_initialization_creates_single_set_of_defaults(self, fetch):
        user, _tenant, company = self._portal()
        statuses = self._run_parallel(
            user, lambda client: client.post("/api/inventory/settings/initialize/", {}, format="json").status_code
        )
        self.assertEqual(sorted(statuses), [200, 200])
        self.assertEqual(Warehouse.objects.filter(company=company).count(), 1)
        self.assertEqual(StorageLocation.objects.filter(company=company).count(), 1)
        self.assertEqual(InventorySettings.objects.filter(company=company).count(), 1)
        self.assertIsNotNone(InventorySettings.objects.get(company=company).initialized_at)

    def test_parallel_warehouse_code_creation_is_serialized(self):
        user, _tenant, company = self._portal()
        statuses = self._run_parallel(
            user,
            lambda client: client.post(
                "/api/inventory/warehouses/", {"code": "ALM-01", "name": "Almacén"}, format="json"
            ).status_code,
        )
        self.assertEqual(sorted(statuses), [201, 400])
        self.assertEqual(Warehouse.objects.filter(company=company, code="ALM-01").count(), 1)

    def test_parallel_category_creation_same_parent_is_serialized(self):
        user, _tenant, company = self._portal()
        root = ProductCategory.objects.create(company=company, name="Raíz")
        statuses = self._run_parallel(
            user,
            lambda client: client.post(
                "/api/inventory/categories/", {"name": "Hija", "parent": root.pk}, format="json"
            ).status_code,
        )
        self.assertEqual(sorted(statuses), [201, 400])
        self.assertEqual(
            ProductCategory.objects.filter(company=company, parent=root, name__iexact="Hija").count(), 1
        )

    def test_parallel_location_creation_same_code_is_serialized(self):
        user, _tenant, company = self._portal()
        warehouse = Warehouse.objects.create(company=company, code="W", name="W")
        statuses = self._run_parallel(
            user,
            lambda client: client.post(
                "/api/inventory/locations/",
                {"warehouse": warehouse.pk, "code": "POS-1", "name": "Posición"},
                format="json",
            ).status_code,
        )
        self.assertEqual(sorted(statuses), [201, 400])
        self.assertEqual(StorageLocation.objects.filter(warehouse=warehouse, code="POS-1").count(), 1)

    def test_database_rejects_cross_company_references(self):
        company_a = _create_company(name="Company A", nit="A1")
        company_b = _create_company(name="Company B", nit="B1")
        ProductCategory.objects.create(company=company_a, name="Raíz A")
        category_b = ProductCategory.objects.create(company=company_b, name="Raíz B")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProductCategory.objects.bulk_create(
                [ProductCategory(company=company_a, parent=category_b, name="Cruzada")]
            )
        warehouse_b = Warehouse.objects.create(company=company_b, code="B", name="B")
        with self.assertRaises(IntegrityError), transaction.atomic():
            StorageLocation.objects.bulk_create(
                [StorageLocation(company=company_a, warehouse=warehouse_b, code="X", name="X")]
            )
        InventorySettings.objects.create(company=company_a)
        with self.assertRaises(IntegrityError), transaction.atomic():
            InventorySettings.objects.filter(company=company_a).update(default_warehouse=warehouse_b)
