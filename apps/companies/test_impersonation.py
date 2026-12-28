from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.audit.models import AuditLog
from apps.companies.models import Company
from apps.tenants.models import Tenant, TenantUser

User = get_user_model()


class CompanyImpersonationTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.superadmin = User.objects.create_user(
            email="super@nuvvi.test",
            password="StrongPassword123!",
            full_name="Super Admin",
            admin_role=User.ROLE_SUPERADMIN,
            is_staff=True,
            is_superuser=True,
        )
        self.support = User.objects.create_user(
            email="support@nuvvi.test",
            password="StrongPassword123!",
            full_name="Support User",
            admin_role=User.ROLE_SUPPORT,
            is_staff=True,
        )
        self.owner = User.objects.create_user(
            email="cliente@empresa.test",
            password="ClientPassword123!",
            full_name="Dueño Empresa",
            admin_role=User.ROLE_COMPANY,
            must_change_password=True,
        )
        self.tenant = Tenant.objects.create(
            name="Empresa Demo SAS",
            legal_name="Empresa Demo SAS",
            nit="900123456",
            email="cliente@empresa.test",
            phone="3001234567",
        )
        TenantUser.objects.create(
            tenant=self.tenant,
            user=self.owner,
            role=TenantUser.Role.OWNER,
            is_active=True,
        )
        self.company = Company.objects.create(
            tenant=self.tenant,
            environment="sandbox",
            legal_name="Empresa Demo SAS",
            nit="900123456",
            email="cliente@empresa.test",
            owner_first_name="Dueño",
            owner_last_name="Empresa",
            owner_user=self.owner,
            country_id="46",
            city_id="1",
            address="Calle 1 # 2-3",
            mobile="3001234567",
            local_status=Company.LOCAL_ACTIVE,
        )

    def test_superadmin_can_impersonate_and_exit_with_audit_logs(self):
        self.client.force_authenticate(user=self.superadmin)
        resp = self.client.post(f"/api/admin/companies/{self.company.id}/impersonate/")
        self.assertEqual(resp.status_code, 200)
        token = resp.data["access"]
        self.assertTrue(resp.data["impersonation"]["active"])
        self.assertEqual(resp.data["target_user"]["id"], self.owner.id)
        self.assertFalse(resp.data["target_user"]["must_change_password"])
        self.assertTrue(
            AuditLog.objects.filter(action="impersonacion_cliente_iniciada").exists()
        )

        # Call /api/auth/me/ using the impersonation JWT
        imp_client = APIClient()
        imp_client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        me = imp_client.get("/api/auth/me/")
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.data["id"], self.owner.id)
        self.assertFalse(me.data["must_change_password"])
        self.assertTrue(me.data["impersonation"]["active"])
        self.assertEqual(me.data["impersonation"]["company_id"], str(self.company.id))
        self.assertEqual(me.data["impersonation"]["impersonated_by_id"], self.superadmin.id)

        # Cannot change client's password while impersonating
        pw = imp_client.post(
            "/api/auth/change-password/",
            {
                "current_password": "ClientPassword123!",
                "password": "AnotherPassword456!",
                "password_confirm": "AnotherPassword456!",
            },
            format="json",
        )
        self.assertEqual(pw.status_code, 403)

        # Exit impersonation logs audit event
        exit_resp = imp_client.post("/api/auth/impersonate/exit/")
        self.assertEqual(exit_resp.status_code, 200)
        self.assertTrue(
            AuditLog.objects.filter(action="impersonacion_cliente_finalizada").exists()
        )

    def test_support_user_cannot_impersonate(self):
        self.client.force_authenticate(user=self.support)
        resp = self.client.post(f"/api/admin/companies/{self.company.id}/impersonate/")
        self.assertEqual(resp.status_code, 403)

    def test_company_without_user_returns_409(self):
        orphan = Company.objects.create(
            tenant=Tenant.objects.create(
                name="Sin Usuario SAS",
                legal_name="Sin Usuario SAS",
                nit="900999888",
                email="sinuser@empresa.test",
                phone="3009998888",
            ),
            environment="sandbox",
            legal_name="Sin Usuario SAS",
            nit="900999888",
            email="sinuser@empresa.test",
            owner_first_name="Sin",
            owner_last_name="Usuario",
            owner_user=None,
            country_id="46",
            city_id="1",
            address="Calle 2 # 3-4",
            mobile="3009998888",
            local_status=Company.LOCAL_ACTIVE,
        )
        self.client.force_authenticate(user=self.superadmin)
        resp = self.client.post(f"/api/admin/companies/{orphan.id}/impersonate/")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.data["code"], "no_client_user")
