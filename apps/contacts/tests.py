from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.audit.models import AuditLog
from apps.companies.models import Company
from apps.tenants.models import Tenant, TenantUser
from .models import CommercialContact


MOCK_CATALOGS = {
    "countries": [{"id": "45", "country_name": "Colombia"}],
    "departments": [{"id": "11", "name_department": "Bogotá D.C."}],
    "cities": [{"id": "149", "name_city": "Bogotá", "department_id": "11"}],
    "identity_documents": [
        {"id": "6", "code": "31", "document_name": "NIT"},
        {"id": "3", "code": "13", "document_name": "Cédula de ciudadanía"},
    ],
    "organization_types": [{"id": "1", "name": "Persona Jurídica"}, {"id": "2", "name": "Persona Natural"}],
    "accounting_regimes": [{"id": "2", "name": "No responsable de IVA"}],
    "fiscal_regimes": [{"id": "5", "name": "No aplica"}],
}


@patch("apps.contacts.serializers.fetch_catalogs", return_value=MOCK_CATALOGS)
@patch("apps.contacts.views.fetch_catalogs", return_value=MOCK_CATALOGS)
class CommercialContactApiTests(TestCase):
    def setUp(self):
        self.owner_a = User.objects.create_user("owner.a@test.com", "Secret123!", full_name="Owner A", admin_role=User.ROLE_COMPANY)
        self.owner_b = User.objects.create_user("owner.b@test.com", "Secret123!", full_name="Owner B", admin_role=User.ROLE_COMPANY)
        self.readonly_a = User.objects.create_user("read.a@test.com", "Secret123!", full_name="Readonly A", admin_role=User.ROLE_COMPANY)

        self.tenant_a = Tenant.objects.create(name="Empresa A", nit="900111222", status=Tenant.Status.ACTIVE)
        self.tenant_b = Tenant.objects.create(name="Empresa B", nit="900333444", status=Tenant.Status.ACTIVE)

        TenantUser.objects.create(tenant=self.tenant_a, user=self.owner_a, role=TenantUser.Role.OWNER, is_active=True)
        TenantUser.objects.create(tenant=self.tenant_a, user=self.readonly_a, role=TenantUser.Role.READONLY, is_active=True)
        TenantUser.objects.create(tenant=self.tenant_b, user=self.owner_b, role=TenantUser.Role.OWNER, is_active=True)

        self.company_a = Company.objects.create(
            tenant=self.tenant_a, owner_user=self.owner_a, legal_name="Empresa A SAS", nit="900111222",
            email="a@test.com", owner_first_name="A", owner_last_name="A", country_id="45", city_id="149",
            address="Calle 1", mobile="+573001112233",
        )
        self.company_b = Company.objects.create(
            tenant=self.tenant_b, owner_user=self.owner_b, legal_name="Empresa B SAS", nit="900333444",
            email="b@test.com", owner_first_name="B", owner_last_name="B", country_id="45", city_id="149",
            address="Calle 2", mobile="+573004445566",
        )
        self.client = APIClient()

    def _sample_payload(self, dni="900123456", name="Comprador Uno SAS"):
        return {
            "identity_document_id": "6",
            "identity_document_code": "31",
            "identity_document_name": "NIT",
            "dni": dni,
            "company_name": name,
            "type_organization_id": 1,
            "tax_regime_id": "2",
            "tax_level_id": "5",
            "email": "compras@uno.test",
            "mobile": "3001234567",
            "country_id": "45",
            "department_id": "11",
            "city_id": "149",
            "address": "Cra 10 # 20-30",
            "postal_code": "110111",
        }

    def test_create_contact_computes_dv_logs_audit_and_builds_matias_preview(self, _v, _s):
        self.client.force_authenticate(self.owner_a)
        res = self.client.post("/api/portal/contacts/", self._sample_payload(), format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["verification_digit"], "8")
        self.assertEqual(res.data["matias_customer_preview"]["dni"], "900123456")
        self.assertEqual(res.data["matias_customer_preview"]["type_organization_id"], 1)
        self.assertTrue(
            AuditLog.objects.filter(tenant=self.tenant_a, action="cliente_comercial_creado").exists()
        )

    def test_duplicate_dni_rejected_within_same_tenant_but_allowed_across_tenants(self, _v, _s):
        self.client.force_authenticate(self.owner_a)
        self.assertEqual(self.client.post("/api/portal/contacts/", self._sample_payload("800555666"), format="json").status_code, 201)
        dup = self.client.post("/api/portal/contacts/", self._sample_payload("800555666", "Duplicado"), format="json")
        self.assertEqual(dup.status_code, 400)

        self.client.force_authenticate(self.owner_b)
        other = self.client.post("/api/portal/contacts/", self._sample_payload("800555666", "Mismo NIT Empresa B"), format="json")
        self.assertEqual(other.status_code, 201)

    def test_strict_tenant_isolation_and_no_hard_delete(self, _v, _s):
        self.client.force_authenticate(self.owner_a)
        created = self.client.post("/api/portal/contacts/", self._sample_payload("901222333"), format="json").data
        contact_id = created["id"]

        # Hard DELETE is disabled
        self.assertEqual(self.client.delete(f"/api/portal/contacts/{contact_id}/").status_code, 405)

        # Empresa B cannot list, retrieve, patch, or toggle Empresa A's contact
        self.client.force_authenticate(self.owner_b)
        self.assertEqual(self.client.get("/api/portal/contacts/").data["count"], 0)
        self.assertEqual(self.client.get(f"/api/portal/contacts/{contact_id}/").status_code, 404)
        self.assertEqual(self.client.patch(f"/api/portal/contacts/{contact_id}/", {"company_name": "Hack"}, format="json").status_code, 404)
        self.assertEqual(self.client.post(f"/api/portal/contacts/{contact_id}/toggle-active/").status_code, 404)
        self.assertEqual(self.client.get(f"/api/portal/contacts/?company_id={self.company_a.id}").status_code, 403)

    def test_search_filter_edit_and_toggle_active(self, _v, _s):
        self.client.force_authenticate(self.owner_a)
        c1 = self.client.post("/api/portal/contacts/", self._sample_payload("900111001", "Alfa Tech SAS"), format="json").data
        self.client.post("/api/portal/contacts/", self._sample_payload("900111002", "Beta Servicios"), format="json")

        search_res = self.client.get("/api/portal/contacts/?search=Alfa")
        self.assertEqual(search_res.data["count"], 1)

        patch_res = self.client.patch(f"/api/portal/contacts/{c1['id']}/", {"company_name": "Alfa Tech Renovada"}, format="json")
        self.assertEqual(patch_res.status_code, 200)
        self.assertEqual(patch_res.data["company_name"], "Alfa Tech Renovada")

        toggle_res = self.client.post(f"/api/portal/contacts/{c1['id']}/toggle-active/")
        self.assertEqual(toggle_res.status_code, 200)
        self.assertFalse(toggle_res.data["is_active"])

        active_only = self.client.get("/api/portal/contacts/?is_active=true")
        self.assertEqual(active_only.data["count"], 1)

    def test_readonly_user_can_read_but_cannot_write(self, _v, _s):
        self.client.force_authenticate(self.owner_a)
        c1 = self.client.post("/api/portal/contacts/", self._sample_payload("900999888"), format="json").data

        self.client.force_authenticate(self.readonly_a)
        self.assertEqual(self.client.get("/api/portal/contacts/").status_code, 200)
        self.assertEqual(self.client.post("/api/portal/contacts/", self._sample_payload("900999889"), format="json").status_code, 403)
        self.assertEqual(self.client.patch(f"/api/portal/contacts/{c1['id']}/", {"company_name": "No"}, format="json").status_code, 403)
        self.assertEqual(self.client.post(f"/api/portal/contacts/{c1['id']}/toggle-active/").status_code, 403)

    def test_portal_catalogs_endpoint_accessible_to_company_user(self, _v, _s):
        self.client.force_authenticate(self.owner_a)
        res = self.client.get("/api/portal/catalogs/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("identity_documents", res.data)
        self.assertIn("cities", res.data)
