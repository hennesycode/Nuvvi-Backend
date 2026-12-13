from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.companies.models import Company
from apps.plans.models import Plan
from apps.subscriptions.models import Subscription
from apps.tenants.models import Tenant, TenantUser
from .models import AuditLog
from .services import write_audit_log


class PortalIsolationAndAuditTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("admin@nuvvi.test", "Secret123!", full_name="Admin NUVVI")
        self.owner_a = User.objects.create_user(
            "a@empresa.test", "Secret123!", full_name="Titular A", admin_role=User.ROLE_COMPANY
        )
        self.owner_b = User.objects.create_user(
            "b@empresa.test", "Secret123!", full_name="Titular B", admin_role=User.ROLE_COMPANY
        )

        self.tenant_a = Tenant.objects.create(name="Empresa A", nit="900111222", status=Tenant.Status.ACTIVE)
        self.tenant_b = Tenant.objects.create(name="Empresa B", nit="900333444", status=Tenant.Status.ACTIVE)

        TenantUser.objects.create(tenant=self.tenant_a, user=self.owner_a, role=TenantUser.Role.OWNER, is_active=True)
        TenantUser.objects.create(tenant=self.tenant_b, user=self.owner_b, role=TenantUser.Role.OWNER, is_active=True)

        self.company_a = Company.objects.create(
            tenant=self.tenant_a,
            owner_user=self.owner_a,
            legal_name="Empresa A SAS",
            nit="900111222",
            email="a@empresa.test",
            owner_first_name="Titular",
            owner_last_name="A",
            country_id="46",
            city_id="1",
            address="Calle 1",
            mobile="+573001112233",
        )
        self.company_b = Company.objects.create(
            tenant=self.tenant_b,
            owner_user=self.owner_b,
            legal_name="Empresa B SAS",
            nit="900333444",
            email="b@empresa.test",
            owner_first_name="Titular",
            owner_last_name="B",
            country_id="46",
            city_id="1",
            address="Calle 2",
            mobile="+573004445566",
        )

        plan = Plan.objects.create(code="inicio", name="NUVVI Inicio", monthly_price=Decimal("24900.00"), is_active=True)
        now = timezone.now()
        Subscription.objects.create(
            tenant=self.tenant_a,
            plan=plan,
            status=Subscription.Status.ACTIVE,
            current_period_start=now,
            current_period_end=now + timedelta(days=30),
            price_snapshot=Decimal("24900.00"),
        )

        write_audit_log(actor=self.owner_a, action="login_empresa_a", entity="auth", message="Ingreso A")
        write_audit_log(actor=self.owner_b, action="login_empresa_b", entity="auth", message="Ingreso B")
        write_audit_log(actor=self.admin, action="evento_interno_nuvvi", entity="admin", message="Global")

        self.client = APIClient()

    def test_company_user_cannot_access_global_admin_activity(self):
        self.client.force_authenticate(self.owner_a)
        res = self.client.get("/api/activity/")
        self.assertEqual(res.status_code, 403)

    def test_superadmin_can_access_global_admin_activity(self):
        self.client.force_authenticate(self.admin)
        res = self.client.get("/api/activity/")
        self.assertEqual(res.status_code, 200)

    def test_portal_activity_is_strictly_scoped_by_tenant_and_sanitized(self):
        self.client.force_authenticate(self.owner_a)
        res = self.client.get("/api/portal/activity/")
        self.assertEqual(res.status_code, 200)
        actions = [item["action"] for item in res.data["results"]]
        self.assertIn("login_empresa_a", actions)
        self.assertNotIn("login_empresa_b", actions)
        self.assertNotIn("evento_interno_nuvvi", actions)
        first = res.data["results"][0]
        self.assertNotIn("ip_address", first)
        self.assertNotIn("request_path", first)

    def test_empresa_a_cannot_query_empresa_b_activity_or_context(self):
        self.client.force_authenticate(self.owner_a)
        act_res = self.client.get(f"/api/portal/activity/?company_id={self.company_b.id}")
        self.assertEqual(act_res.status_code, 403)

        ctx_res = self.client.get(f"/api/auth/portal-context/?company_id={self.company_b.id}")
        self.assertEqual(ctx_res.status_code, 403)

    def test_write_audit_log_auto_assigns_tenant_for_company_users(self):
        log_a = AuditLog.objects.get(action="login_empresa_a")
        log_b = AuditLog.objects.get(action="login_empresa_b")
        log_admin = AuditLog.objects.get(action="evento_interno_nuvvi")
        self.assertEqual(log_a.tenant_id, self.tenant_a.id)
        self.assertEqual(log_b.tenant_id, self.tenant_b.id)
        self.assertIsNone(log_admin.tenant_id)

    def test_multi_company_user_does_not_guess_arbitrary_tenant(self):
        TenantUser.objects.create(tenant=self.tenant_b, user=self.owner_a, role=TenantUser.Role.ADMIN, is_active=True)
        ambiguous_log = write_audit_log(actor=self.owner_a, action="accion_ambigua", entity="portal", message="Sin contexto")
        self.assertIsNone(ambiguous_log.tenant_id)
        explicit_log = write_audit_log(actor=self.owner_a, tenant=self.tenant_b, action="accion_explicita", entity="portal", message="Con tenant")
        self.assertEqual(explicit_log.tenant_id, self.tenant_b.id)

    def test_suspended_user_cannot_use_existing_jwt_token(self):
        from rest_framework_simplejwt.tokens import RefreshToken
        token = str(RefreshToken.for_user(self.owner_a).access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(self.client.get("/api/auth/portal-context/").status_code, 200)

        self.owner_a.is_active = False
        self.owner_a.save(update_fields=["is_active"])
        self.assertEqual(self.client.get("/api/auth/portal-context/").status_code, 401)
        self.assertEqual(self.client.get("/api/portal/activity/").status_code, 401)
        self.assertEqual(self.client.get("/api/auth/me/").status_code, 401)

    def test_company_admin_role_never_grants_global_nuvvi_privileges(self):
        company_admin = User.objects.create_user(
            "empadmin@empresa.test", "Secret123!", full_name="Admin Empresa", admin_role=User.ROLE_COMPANY
        )
        TenantUser.objects.create(tenant=self.tenant_a, user=company_admin, role=TenantUser.Role.ADMIN, is_active=True)
        self.client.force_authenticate(company_admin)
        for endpoint in ("/api/activity/", "/api/admin-users/", "/api/admin/companies/", "/api/subscriptions/"):
            res = self.client.get(endpoint)
            self.assertEqual(res.status_code, 403, f"Expected 403 for {endpoint}, got {res.status_code}")
        self.assertEqual(self.client.get("/api/auth/portal-context/").status_code, 200)
        self.assertEqual(self.client.get("/api/portal/activity/").status_code, 200)
