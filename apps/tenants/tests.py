from rest_framework.test import APITestCase

from apps.accounts.models import User
from .models import Tenant, TenantUser


class TenantApiAuthorizationTests(APITestCase):
    def setUp(self):
        self.customer = User.objects.create_user(
            email="customer@example.test", password="safe-password", admin_role=User.ROLE_COMPANY,
        )
        self.tenant = Tenant.objects.create(name="Cuenta privada")
        TenantUser.objects.create(tenant=self.tenant, user=self.customer, role=TenantUser.Role.OWNER)

    def test_customer_cannot_list_or_create_tenants(self):
        self.client.force_authenticate(self.customer)

        self.assertEqual(self.client.get("/api/tenants/").status_code, 403)
        self.assertEqual(self.client.post("/api/tenants/", {"name": "No autorizado"}).status_code, 403)

    def test_customer_cannot_read_or_escalate_tenant_membership(self):
        self.client.force_authenticate(self.customer)

        self.assertEqual(self.client.get("/api/tenant-users/").status_code, 403)
        response = self.client.post("/api/tenant-users/", {
            "tenant": self.tenant.pk, "user": self.customer.pk,
            "role": TenantUser.Role.ADMIN, "is_active": True,
        })
        self.assertEqual(response.status_code, 403)
        self.assertEqual(TenantUser.objects.get(tenant=self.tenant, user=self.customer).role, TenantUser.Role.OWNER)

    def test_anonymous_cannot_access_tenants(self):
        self.assertEqual(self.client.get("/api/tenants/").status_code, 401)
