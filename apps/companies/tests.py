from unittest.mock import patch

from django.test import TestCase

from apps.dian.matias_service import encrypt_secret
from apps.dian.models import MatiasConnection
from apps.accounts.models import User
from rest_framework.test import APIRequestFactory, force_authenticate

from .models import Company, CompanyProviderLink, CompanySyncAttempt
from .serializers import CompanyCreateSerializer
from .services import CompanyApplicationService, MatiasCompanyClient, extract_remote_company, provider_status_for_remote
from .views import CompanyDianConfigurationView, CompanyIdentityCheckView


class MatiasCompanySyncTests(TestCase):
    def setUp(self):
        self.connection = MatiasConnection.objects.create(
            environment=MatiasConnection.ENVIRONMENT_SANDBOX,
            base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
            parent_company_uuid="parent-uuid",
            encrypted_access_token=encrypt_secret("test-pat"),
            enabled=True,
            operational_status=MatiasConnection.OP_READY,
        )
        self.service = CompanyApplicationService(environment=MatiasConnection.ENVIRONMENT_SANDBOX)

    def test_create_serializer_enforces_matias_length_and_password_limits(self):
        serializer = CompanyCreateSerializer(data={
            "company_name": "x" * 101,
            "nit": "1" * 16,
            "first_name": "x" * 101,
            "last_name": "x" * 101,
            "password": "1234567",
        })

        self.assertFalse(serializer.is_valid())
        self.assertIn("company_name", serializer.errors)
        self.assertIn("nit", serializer.errors)
        self.assertIn("first_name", serializer.errors)
        self.assertIn("last_name", serializer.errors)
        self.assertIn("password", serializer.errors)

    def test_documented_customer_record_uuid_and_is_active_are_recognized(self):
        remote = extract_remote_company({
            "client_uuid": "customer-uuid", "company_name": "Empresa", "dni": "900123456",
            "email": "empresa@example.test", "active": 1, "company": {"active": 0},
        })

        self.assertEqual(remote["client_uuid"], "customer-uuid")
        self.assertFalse(remote["enabled"])
        self.assertEqual(provider_status_for_remote(remote), CompanyProviderLink.STATUS_REMOTE_DISABLED)

    @patch.object(MatiasCompanyClient, "_request")
    def test_customer_listing_reads_all_documented_pages(self, request_mock):
        request_mock.side_effect = [
            {
                "ok": True, "status_code": 200,
                "data": {"success": True, "dataRecords": {"current_page": 1, "last_page": 2, "data": [
                    {"uuid": "client-1", "company_name": "Empresa 1", "dni": "900123451", "email": "one@example.test"}
                ]}},
            },
            {
                "ok": True, "status_code": 200,
                "data": {"success": True, "dataRecords": {"current_page": 2, "last_page": 2, "data": [
                    {"uuid": "client-2", "company_name": "Empresa 2", "dni": "900123452", "email": "two@example.test"}
                ]}},
            },
            {
                "ok": True, "status_code": 200,
                "data": {"success": True, "dataRecords": {"current_page": 1, "last_page": 1, "data": []}},
            },
        ]

        remotes, response = self.service.list_all_remote_companies()

        self.assertTrue(response["ok"])
        self.assertEqual([item["uuid"] for item in remotes], ["client-1", "client-2"])
        self.assertEqual(request_mock.call_count, 3)
        self.assertEqual(request_mock.call_args_list[0].args[0], "/company/customers?is_active=1")
        self.assertEqual(request_mock.call_args_list[1].args[0], "/company/customers?is_active=1&page=2")
        self.assertEqual(request_mock.call_args_list[2].args[0], "/company/customers?is_active=0")

    @patch.object(MatiasCompanyClient, "_request")
    def test_dian_proxy_scopes_requests_to_enabled_customer_and_records_history(self, request_mock):
        admin = User.objects.create_superuser(email="admin@example.test", password="secure-pass-123")
        company = Company.objects.create(
            environment="sandbox", legal_name="Empresa DIAN", nit="900123456", email="dian@example.test",
            owner_first_name="Test", owner_last_name="Owner", country_id="1", city_id="1",
            address="Calle 1", mobile="+573001234567",
        )
        CompanyProviderLink.objects.create(
            company=company, environment="sandbox", matias_client_uuid="customer-uuid", enabled_in_provider=True,
        )
        request_mock.return_value = {"ok": True, "status_code": 200, "data": {"data": []}, "response_time_ms": 5, "endpoint": "/software"}
        request = APIRequestFactory().get("/api/admin/companies/x/dian/?resource=software&environment=sandbox")
        force_authenticate(request, user=admin)

        response = CompanyDianConfigurationView.as_view()(request, pk=company.pk)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(request_mock.call_args.args[0], "/software?client_uuid=customer-uuid")
        self.assertEqual(CompanySyncAttempt.objects.filter(company=company, operation="DIAN_GET_software", successful=True).count(), 1)

    @patch.object(MatiasCompanyClient, "_request")
    def test_dian_proxy_uses_published_run_test_endpoint(self, request_mock):
        admin = User.objects.create_superuser(email="admin2@example.test", password="secure-pass-123")
        company = Company.objects.create(
            environment="sandbox", legal_name="Empresa DIAN 2", nit="900123457", email="dian2@example.test",
            owner_first_name="Test", owner_last_name="Owner", country_id="1", city_id="1",
            address="Calle 1", mobile="+573001234567",
        )
        CompanyProviderLink.objects.create(company=company, environment="sandbox", matias_client_uuid="customer-uuid", enabled_in_provider=True)
        request_mock.return_value = {"ok": True, "status_code": 200, "data": {"success": True}, "response_time_ms": 5, "endpoint": "/document/run-test"}
        request = APIRequestFactory().post("/api/admin/companies/x/dian/", {"resource": "software", "action": "run-test", "software_id": 23, "environment": "sandbox"}, format="json")
        force_authenticate(request, user=admin)

        response = CompanyDianConfigurationView.as_view()(request, pk=company.pk)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(request_mock.call_args.args[0], "/document/run-test?client_uuid=customer-uuid")
        self.assertEqual(request_mock.call_args.kwargs["payload"], {"software_id": 23})

    @patch.object(MatiasCompanyClient, "_request")
    def test_certificate_upload_uses_documented_payload_without_exposing_password(self, request_mock):
        admin = User.objects.create_superuser(email="admin3@example.test", password="secure-pass-123")
        company = Company.objects.create(
            environment="sandbox", legal_name="Empresa Cert", nit="900123458", email="cert@example.test",
            owner_first_name="Test", owner_last_name="Owner", country_id="1", city_id="1",
            address="Calle 1", mobile="+573001234567",
        )
        CompanyProviderLink.objects.create(company=company, environment="sandbox", matias_client_uuid="customer-uuid", enabled_in_provider=True)
        request_mock.return_value = {"ok": True, "status_code": 200, "data": {"success": True, "password": "must-not-leak"}, "response_time_ms": 4, "endpoint": "/certificate"}
        request = APIRequestFactory().post("/api/admin/companies/x/dian/", {"resource": "certificate", "action": "upload", "certificate": "data:application/x-pkcs12;base64,YQ==", "password": "secret-pass", "description": "Sandbox"}, format="json")
        force_authenticate(request, user=admin)

        response = CompanyDianConfigurationView.as_view()(request, pk=company.pk)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(request_mock.call_args.args[0], "/certificate?client_uuid=customer-uuid")
        self.assertEqual(request_mock.call_args.kwargs["method"], "POST")
        self.assertEqual(request_mock.call_args.kwargs["payload"]["password"], "secret-pass")
        self.assertEqual(response.data["password"], "***")
        self.assertNotIn("secret-pass", str(CompanySyncAttempt.objects.get(company=company).error_message))

    @patch.object(MatiasCompanyClient, "_request")
    def test_certificate_renewal_uses_documented_certificate_id_route(self, request_mock):
        admin = User.objects.create_superuser(email="admin4@example.test", password="secure-pass-123")
        company = Company.objects.create(
            environment="sandbox", legal_name="Empresa Cert 2", nit="900123459", email="cert2@example.test",
            owner_first_name="Test", owner_last_name="Owner", country_id="1", city_id="1",
            address="Calle 1", mobile="+573001234567",
        )
        CompanyProviderLink.objects.create(company=company, environment="sandbox", matias_client_uuid="customer-uuid", enabled_in_provider=True)
        request_mock.return_value = {"ok": True, "status_code": 200, "data": {"success": True}, "response_time_ms": 4, "endpoint": "/certificate/19"}
        request = APIRequestFactory().post("/api/admin/companies/x/dian/", {"resource": "certificate", "action": "renew", "id": 19, "certificate": "data:application/x-pkcs12;base64,YQ==", "password": "secret-pass", "environment": "sandbox"}, format="json")
        force_authenticate(request, user=admin)

        response = CompanyDianConfigurationView.as_view()(request, pk=company.pk)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(request_mock.call_args.args[0], "/certificate/19?client_uuid=customer-uuid")
        self.assertEqual(request_mock.call_args.kwargs["method"], "PUT")

    @patch("apps.companies.services.matias_request")
    def test_reconcile_imports_remote_customer_into_local_company_list(self, request_mock):
        active_response = {
            "ok": True, "status_code": 200,
            "data": {"success": True, "dataRecords": {"last_page": 1, "data": [{
                "id": 42,
                "client_uuid": "client-uuid-42",
                "company_name": "Empresa de prueba",
                "dni": "900123456",
                "email": "facturacion@example.test",
                "active": 1,
            }]}},
            "response_time_ms": 18,
            "error": "",
            "endpoint": "/company/customers",
        }
        inactive_response = {
            **active_response,
            "data": {"success": True, "dataRecords": {"last_page": 1, "data": []}},
        }
        request_mock.side_effect = lambda _connection, endpoint, **_kwargs: (
            active_response if "is_active=1" in endpoint else inactive_response
        )

        result = self.service.synchronize_remote_companies()

        self.assertEqual(result, {"remote_count": 1, "imported": 1, "updated": 0, "archived": 0, "skipped": 0})
        company = Company.objects.get(environment="sandbox", nit="900123456")
        link = company.provider_links.get(environment="sandbox")
        self.assertEqual(company.legal_name, "Empresa de prueba")
        self.assertEqual(company.onboarding_status, Company.ONBOARDING_TAX_INFORMATION_PENDING)
        self.assertIsNone(company.owner_user)
        self.assertEqual(link.matias_client_uuid, "client-uuid-42")
        self.assertEqual(link.provider_status, CompanyProviderLink.STATUS_REGISTERED)

    @patch("apps.companies.services.matias_request")
    def test_reconcile_is_idempotent_for_an_already_imported_customer(self, request_mock):
        payload = {"success": True, "dataRecords": {"last_page": 1, "data": [{
            "id": 42, "client_uuid": "client-uuid-42", "company_name": "Empresa de prueba",
            "dni": "900123456", "email": "facturacion@example.test", "active": 1,
        }]}}
        active_response = {"ok": True, "status_code": 200, "data": payload, "response_time_ms": 10, "error": "", "endpoint": "/company/customers"}
        inactive_response = {
            **active_response,
            "data": {"success": True, "dataRecords": {"last_page": 1, "data": []}},
        }
        request_mock.side_effect = lambda _connection, endpoint, **_kwargs: (
            active_response if "is_active=1" in endpoint else inactive_response
        )

        self.service.synchronize_remote_companies()
        result = self.service.synchronize_remote_companies()

        self.assertEqual(result["imported"], 0)
        self.assertEqual(result["updated"], 1)
        self.assertEqual(Company.objects.filter(environment="sandbox", nit="900123456").count(), 1)

    @patch("apps.companies.services.write_audit_log")
    @patch("apps.companies.services.matias_request")
    def test_reconcile_imports_and_updates_disabled_archived_customers_from_matias(self, request_mock, _audit_mock):
        from django.utils import timezone
        from .views import CompanyListCreateView

        owner = User.objects.create_user(email="became-disabled@example.test", full_name="Owner Disabled", is_active=True)
        existing_active = Company.objects.create(
            environment="sandbox", legal_name="Se Deshabilitó en MATIAS", nit="900222333",
            email="became-disabled@example.test", owner_first_name="Owner", owner_last_name="Disabled",
            owner_user=owner, country_id="1", city_id="1", address="Calle 2", mobile="+573001112233",
            local_status=Company.LOCAL_ACTIVE,
        )
        CompanyProviderLink.objects.create(
            company=existing_active, environment="sandbox", matias_client_uuid="uuid-became-disabled",
            provider_status=CompanyProviderLink.STATUS_REGISTERED, enabled_in_provider=True,
        )
        existing_archived_no_link = Company.objects.create(
            environment="sandbox", legal_name="Ya Archivada Sin Link", nit="900444555",
            email="already-archived@example.test", owner_first_name="Arch", owner_last_name="Local",
            country_id="1", city_id="1", address="Calle 3", mobile="+573001112244",
            local_status=Company.LOCAL_ARCHIVED, archived_at=timezone.now(),
        )

        active_response = {
            "ok": True,
            "status_code": 200,
            "data": {"success": True, "dataRecords": {"last_page": 1, "data": [
                # Active endpoint WITHOUT explicit active/is_active flag should stay enabled.
                {"id": 10, "client_uuid": "uuid-active-noflag", "company_name": "Activa Sin Flag", "dni": "900111000", "email": "activa@example.test"},
            ]}},
            "response_time_ms": 12,
            "error": "",
            "endpoint": "/company/customers?is_active=1",
        }
        inactive_response = {
            "ok": True,
            "status_code": 200,
            "data": {"success": True, "dataRecords": {"last_page": 1, "data": [
                {"id": 20, "client_uuid": "uuid-new-disabled", "company_name": "Nueva Deshabilitada", "dni": "900999888", "email": "disabled@example.test", "active": 0},
                {"id": 21, "client_uuid": "uuid-became-disabled", "company_name": "Se Deshabilitó en MATIAS", "dni": "900222333", "email": "became-disabled@example.test", "active": 0},
                {"id": 22, "client_uuid": "uuid-archived-nolink", "company_name": "Ya Archivada Sin Link", "dni": "900444555", "email": "already-archived@example.test", "active": 0},
            ]}},
            "response_time_ms": 14,
            "error": "",
            "endpoint": "/company/customers?is_active=0",
        }
        request_mock.side_effect = lambda _connection, endpoint, **_kwargs: (
            active_response if "is_active=1" in endpoint else inactive_response
        )

        result = self.service.synchronize_remote_companies()
        self.assertEqual(result, {"remote_count": 4, "imported": 2, "updated": 2, "archived": 3, "skipped": 0})

        active_company = Company.objects.get(environment="sandbox", nit="900111000")
        self.assertEqual(active_company.local_status, Company.LOCAL_ACTIVE)
        self.assertIsNone(active_company.archived_at)
        self.assertEqual(active_company.provider_links.get(environment="sandbox").provider_status, CompanyProviderLink.STATUS_REGISTERED)

        new_disabled = Company.objects.get(environment="sandbox", nit="900999888")
        self.assertEqual(new_disabled.local_status, Company.LOCAL_ARCHIVED)
        self.assertIsNotNone(new_disabled.archived_at)
        new_disabled_link = new_disabled.provider_links.get(environment="sandbox")
        self.assertEqual(new_disabled_link.provider_status, CompanyProviderLink.STATUS_REMOTE_DISABLED)
        self.assertFalse(new_disabled_link.enabled_in_provider)

        existing_active.refresh_from_db()
        owner.refresh_from_db()
        self.assertEqual(existing_active.local_status, Company.LOCAL_ARCHIVED)
        self.assertIsNotNone(existing_active.archived_at)
        self.assertFalse(owner.is_active)
        self.assertEqual(existing_active.provider_links.get(environment="sandbox").provider_status, CompanyProviderLink.STATUS_REMOTE_DISABLED)

        existing_archived_no_link.refresh_from_db()
        self.assertEqual(existing_archived_no_link.local_status, Company.LOCAL_ARCHIVED)
        self.assertEqual(existing_archived_no_link.provider_links.get(environment="sandbox").matias_client_uuid, "uuid-archived-nolink")

        # API list hides archived by default, shows them when filtering ARCHIVED or REMOTE_DISABLED.
        admin = User.objects.create_superuser(email="sync-admin@example.test", password="secure-pass-123")
        factory = APIRequestFactory()
        req_default = factory.get("/api/admin/companies/?environment=sandbox")
        force_authenticate(req_default, user=admin)
        res_default = CompanyListCreateView.as_view()(req_default)
        self.assertEqual([row["nit"] for row in res_default.data], ["900111000"])

        req_archived = factory.get("/api/admin/companies/?environment=sandbox&local_status=ARCHIVED")
        force_authenticate(req_archived, user=admin)
        res_archived = CompanyListCreateView.as_view()(req_archived)
        self.assertEqual(set(row["nit"] for row in res_archived.data), {"900999888", "900222333", "900444555"})

        req_disabled = factory.get("/api/admin/companies/?environment=sandbox&provider_status=REMOTE_DISABLED")
        force_authenticate(req_disabled, user=admin)
        res_disabled = CompanyListCreateView.as_view()(req_disabled)
        self.assertEqual(set(row["nit"] for row in res_disabled.data), {"900999888", "900222333", "900444555"})

    def test_company_endpoints_follow_published_client_uuid_routes(self):
        client = MatiasCompanyClient(self.connection)
        with patch.object(client, "_request", return_value={"ok": True}) as request_mock:
            client.update_company(client_uuid="client-uuid", payload={"name": "Updated"})
            self.assertEqual(request_mock.call_args.args[0], "/company/customers/client-uuid")
            self.assertEqual(request_mock.call_args.kwargs["method"], "PUT")
            client.enable_company(client_uuid="client-uuid")
            self.assertEqual(request_mock.call_args.args[0], "/company/customers/client-uuid/enable")
            client.disable_company(client_uuid="client-uuid")
            self.assertEqual(request_mock.call_args.args[0], "/company/customers/client-uuid")
            self.assertEqual(request_mock.call_args.kwargs["method"], "DELETE")
            client.update_setting(client_uuid="client-uuid", setting_id=123, value="1")
            self.assertEqual(request_mock.call_args.args[0], "/company/settings?client_uuid=client-uuid")
            self.assertEqual(request_mock.call_args.kwargs["method"], "PUT")
            self.assertEqual(
                request_mock.call_args.kwargs["payload"],
                {"records": '[{"id":123,"value":"1"}]'},
            )

    @patch("apps.companies.services.write_audit_log")
    @patch.object(MatiasCompanyClient, "create_company")
    @patch.object(MatiasCompanyClient, "list_companies")
    def test_create_sends_selected_matias_catalog_values(self, list_mock, create_mock, _audit_mock):
        list_mock.return_value = {"ok": True, "status_code": 200, "data": {"success": True, "dataRecords": {"data": []}}}
        create_mock.return_value = {"ok": False, "status_code": 422, "error": "Rejected", "error_type": "HTTP", "data": {}, "endpoint": "/company/parent-uuid/customer"}
        data = {
            "nit": "900123459", "email": "new-company@example.test", "company_name": "New Company",
            "first_name": "New", "last_name": "Owner", "password": "safe-password-123",
            "password_confirmation": "safe-password-123", "country_id": "1", "city_id": "1",
            "identity_document_id": "3", "organization_type_id": "1",
            "accounting_regime_id": "2", "fiscal_regime_id": "5",
            "address": "Calle 1", "mobile": "+573001234567", "phone": "",
        }

        with self.assertRaisesRegex(ValueError, "Rejected"):
            self.service.create_company(data=data, request_id="create-company-request")

        company = Company.objects.get(nit="900123459")
        attempt = CompanySyncAttempt.objects.get(request_identifier="create-company-request")
        self.assertEqual(attempt.company_id, company.id)
        self.assertEqual(create_mock.call_args.kwargs["payload"]["identity_document_id"], 3)
        self.assertEqual(create_mock.call_args.kwargs["payload"]["type_organization_id"], 1)
        self.assertEqual(create_mock.call_args.kwargs["payload"]["tax_regime_id"], 2)
        self.assertEqual(create_mock.call_args.kwargs["payload"]["tax_level_id"], 5)

    @patch.object(MatiasCompanyClient, "create_company")
    @patch.object(MatiasCompanyClient, "list_companies")
    def test_retry_after_uncertain_create_reconciles_without_posting_again(self, list_mock, create_mock):
        company = Company.objects.create(
            environment="sandbox", legal_name="Empresa pendiente", nit="900123459",
            email="pending@example.test", owner_first_name="New", owner_last_name="Owner",
            country_id="1", city_id="1", address="Calle 1", mobile="+573001234567",
        )
        link = CompanyProviderLink.objects.create(
            company=company, environment="sandbox",
            provider_status=CompanyProviderLink.STATUS_PENDING_CREATION,
        )
        CompanySyncAttempt.objects.create(
            company=company, operation="CREATE", request_identifier="uncertain-create",
            http_method="POST", http_status=0, error_code="TIMEOUT",
            error_message="timeout",
        )
        list_mock.return_value = {
            "ok": True, "status_code": 200,
            "data": {"success": True, "dataRecords": {"data": [], "last_page": 1}},
            "response_time_ms": 5, "endpoint": "/company/customers",
        }
        data = {
            "nit": "900123459", "email": "pending@example.test", "company_name": "Empresa pendiente",
            "first_name": "New", "last_name": "Owner", "password": "safe-password-123",
            "password_confirmation": "safe-password-123", "country_id": "1", "city_id": "1",
            "identity_document_id": "3", "organization_type_id": "1",
            "accounting_regime_id": "1", "fiscal_regime_id": "5",
            "address": "Calle 1", "mobile": "+573001234567", "phone": "",
        }

        result = self.service.create_company(data=data, request_id="uncertain-create")

        self.assertEqual(result, company)
        create_mock.assert_not_called()
        link.refresh_from_db()
        self.assertEqual(link.provider_status, CompanyProviderLink.STATUS_PENDING_CREATION)
        self.assertEqual(link.last_error_code, "REMOTE_CREATION_UNCONFIRMED")

    @patch("apps.companies.services.write_audit_log")
    @patch.object(MatiasCompanyClient, "disable_company")
    def test_delete_archives_locally_only_after_provider_confirms_disable(self, disable_mock, _audit_mock):
        owner = User.objects.create_user(email="owner@example.test", full_name="Company Owner")
        company = Company.objects.create(
            environment="sandbox", legal_name="Empresa para eliminar", nit="900123456",
            email="owner@example.test", owner_first_name="Company", owner_last_name="Owner",
            owner_user=owner, country_id="1", city_id="1", address="Calle 1", mobile="+573001234567",
        )
        link = CompanyProviderLink.objects.create(company=company, environment="sandbox", matias_client_uuid="client-uuid")
        disable_mock.return_value = {"ok": True, "status_code": 200, "data": {"success": True}}

        self.service.archive_company(company)

        company.refresh_from_db()
        owner.refresh_from_db()
        link.refresh_from_db()
        self.assertEqual(company.local_status, Company.LOCAL_ARCHIVED)
        self.assertFalse(owner.is_active)
        self.assertFalse(link.enabled_in_provider)
        self.assertEqual(link.provider_status, CompanyProviderLink.STATUS_REMOTE_DISABLED)
        disable_mock.assert_called_once_with(client_uuid="client-uuid")

    @patch("apps.companies.services.write_audit_log")
    @patch.object(MatiasCompanyClient, "disable_company")
    def test_delete_blocked_when_tenant_has_active_or_suspended_subscription(self, disable_mock, _audit_mock):
        from datetime import timedelta
        from decimal import Decimal
        from django.utils import timezone
        from apps.plans.models import Plan
        from apps.subscriptions.models import Subscription
        from apps.tenants.models import Tenant
        from .services import CompanyValidationError

        tenant = Tenant.objects.create(name="Empresa con Suscripción", nit="900888777", email="sub@example.test")
        plan = Plan.objects.create(
            code="plan-archive-guard",
            name="Plan Guard",
            plan_type=Plan.PlanType.BILLING,
            monthly_price=Decimal("40000.00"),
            is_active=True,
        )
        company = Company.objects.create(
            tenant=tenant, environment="sandbox", legal_name="Empresa con Suscripción", nit="900888777",
            email="sub@example.test", owner_first_name="Ana", owner_last_name="Test",
            country_id="1", city_id="1", address="Calle 1", mobile="+573001234567",
        )
        now = timezone.now()
        sub = Subscription.objects.create(
            tenant=tenant,
            plan=plan,
            status=Subscription.Status.ACTIVE,
            billing_cycle=Subscription.BillingCycle.MONTHLY,
            current_period_start=now,
            current_period_end=now + timedelta(days=30),
        )

        with self.assertRaises(CompanyValidationError) as ctx:
            self.service.archive_company(company)
        self.assertIn(f"#{sub.pk}", str(ctx.exception))
        disable_mock.assert_not_called()

        sub.status = Subscription.Status.ARCHIVED
        sub.save(update_fields=["status"])
        company_result = self.service.archive_company(company)
        company_result.refresh_from_db()
        self.assertEqual(company_result.local_status, Company.LOCAL_ARCHIVED)
        self.assertIsNotNone(company_result.archived_at)

    @patch.object(MatiasCompanyClient, "disable_company")
    def test_delete_does_not_archive_when_provider_rejects_disable(self, disable_mock):
        company = Company.objects.create(
            environment="sandbox", legal_name="Empresa activa", nit="900123457",
            email="active@example.test", owner_first_name="Company", owner_last_name="Owner",
            country_id="1", city_id="1", address="Calle 1", mobile="+573001234567",
        )
        CompanyProviderLink.objects.create(company=company, environment="sandbox", matias_client_uuid="client-uuid")
        disable_mock.return_value = {"ok": False, "status_code": 503, "error": "Proveedor no disponible", "data": {}}

        with self.assertRaisesRegex(ValueError, "Proveedor no disponible"):
            self.service.archive_company(company)

        company.refresh_from_db()
        self.assertIsNone(company.archived_at)
        self.assertEqual(company.local_status, Company.LOCAL_ACTIVE)

    @patch("apps.companies.services.write_audit_log")
    @patch.object(MatiasCompanyClient, "update_company")
    def test_local_only_company_edits_do_not_call_provider_update(self, update_mock, _audit_mock):
        company = Company.objects.create(
            environment="sandbox", legal_name="Empresa estable", nit="900123460",
            email="stable@example.test", owner_first_name="Company", owner_last_name="Owner",
            country_id="1", city_id="1", address="Calle 1", mobile="+573001234567",
        )
        CompanyProviderLink.objects.create(
            company=company, environment="sandbox", matias_company_id="42", matias_client_uuid="client-uuid",
        )

        self.service.update_company(company, data={"address": "Carrera 10 #20-30", "notes": "Actualizado"})

        company.refresh_from_db()
        self.assertEqual(company.address, "Carrera 10 #20-30")
        self.assertEqual(company.notes, "Actualizado")
        update_mock.assert_not_called()

    def test_identity_check_returns_duplicate_flags_without_company_payload(self):
        admin = User.objects.create_superuser(email="admin@example.test", full_name="Admin", password="safe-password")
        Company.objects.create(
            environment="sandbox", legal_name="Empresa existente", nit="900123458",
            email="existing@example.test", owner_first_name="Empresa", owner_last_name="Existente",
            country_id="1", city_id="1", address="Calle 1", mobile="+573001234567",
        )
        request = APIRequestFactory().get("/api/admin/companies/identity-check/", {
            "environment": "sandbox", "nit": "900123458", "email": "EXISTING@example.test",
        })
        force_authenticate(request, user=admin)

        response = CompanyIdentityCheckView.as_view()(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["nit_exists"], True)
        self.assertEqual(response.data["email_exists"], True)
        self.assertEqual(response.data["email_domain_valid"], False)

        CompanySyncAttempt.objects.create(company=Company.objects.get(nit="900123458"), operation="CREATE", request_identifier="retry-key")
        retry_request = APIRequestFactory().get("/api/admin/companies/identity-check/", {
            "environment": "sandbox", "request_id": "retry-key", "nit": "900123458", "email": "existing@example.test",
        })
        force_authenticate(retry_request, user=admin)

        retry_response = CompanyIdentityCheckView.as_view()(retry_request)

        self.assertEqual(retry_response.data["nit_exists"], False)
        self.assertEqual(retry_response.data["email_exists"], False)

    @patch("apps.companies.services.write_audit_log")
    @patch.object(MatiasCompanyClient, "get_company")
    @patch.object(MatiasCompanyClient, "create_company")
    @patch.object(MatiasCompanyClient, "list_companies")
    def test_create_extracts_datarecords_uuid_and_sends_optional_trade_name(self, list_mock, create_mock, get_mock, _audit_mock):
        list_mock.return_value = {"ok": True, "status_code": 200, "data": {"success": True, "dataRecords": {"data": []}}}
        create_mock.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {
                "success": True,
                "dataRecords": {
                    "id": 987,
                    "uuid": "created-client-uuid-987",
                    "company_name": "CLIENT DEMO SAS",
                    "trade_name": "Client Express",
                    "dni": "900888777",
                    "email": "client987@example.test",
                },
            },
            "endpoint": "/company/parent-uuid/customer",
        }
        get_mock.return_value = {"ok": True, "status_code": 200, "data": {"uuid": "created-client-uuid-987"}}
        data = {
            "nit": "900888777", "email": "client987@example.test", "company_name": "Client Demo SAS",
            "trade_name": "Client Express", "first_name": "Ana", "last_name": "Gomez",
            "password": "SafePassword123!", "password_confirmation": "SafePassword123!",
            "country_id": "45", "city_id": "149", "identity_document_id": "3",
            "organization_type_id": "1", "accounting_regime_id": "1", "fiscal_regime_id": "5",
            "address": "Calle 10 # 20-30", "mobile": "+573001234567", "phone": "",
        }

        company = self.service.create_company(data=data, request_id="create-client-with-trade-name")

        self.assertEqual(company.trade_name, "Client Express")
        payload = create_mock.call_args.kwargs["payload"]
        self.assertEqual(payload["trade_name"], "Client Express")
        self.assertNotIn("phone", payload)
        link = company.provider_links.get(environment="sandbox")
        self.assertEqual(link.matias_client_uuid, "created-client-uuid-987")
        self.assertEqual(link.matias_company_id, "987")
        self.assertEqual(link.provider_status, CompanyProviderLink.STATUS_REGISTERED)
        self.assertTrue(link.enabled_in_provider)
        # Pre-check list_companies called twice (is_active=1 and 0), no post-create recovery listing needed.
        self.assertEqual(list_mock.call_count, 2)

    @patch.object(MatiasCompanyClient, "get_company")
    @patch.object(MatiasCompanyClient, "create_company")
    @patch.object(MatiasCompanyClient, "list_companies")
    def test_create_persists_company_and_sync_attempt_with_real_audit_log(self, list_mock, create_mock, get_mock):
        list_mock.return_value = {"ok": True, "status_code": 200, "data": {"success": True, "dataRecords": {"data": []}}}
        create_mock.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {"success": True, "dataRecords": {"id": 988, "uuid": "created-client-uuid-988"}},
            "endpoint": "/company/parent-uuid/customer",
        }
        get_mock.return_value = {"ok": True, "status_code": 200, "data": {"uuid": "created-client-uuid-988"}}
        data = {
            "nit": "900888778", "email": "client988@example.test", "company_name": "Client Real Audit SAS",
            "first_name": "Ana", "last_name": "Gomez",
            "password": "SafePassword123!", "password_confirmation": "SafePassword123!",
            "country_id": "45", "city_id": "149", "identity_document_id": "3",
            "organization_type_id": "1", "accounting_regime_id": "1", "fiscal_regime_id": "5",
            "address": "Calle 10 # 20-30", "mobile": "+573001234567", "phone": "",
        }

        company = self.service.create_company(data=data, request_id="create-client-real-audit")

        self.assertTrue(Company.objects.filter(pk=company.pk).exists())
        self.assertTrue(CompanySyncAttempt.objects.filter(company=company, request_identifier="create-client-real-audit").exists())

    def test_delete_archives_locally_when_client_not_registered_in_provider(self):
        owner = User.objects.create_user(email="unsynced@example.test", full_name="Unsynced Owner")
        company = Company.objects.create(
            environment="sandbox", legal_name="Cliente no sincronizado", nit="900999111",
            email="unsynced@example.test", owner_first_name="Unsynced", owner_last_name="Owner",
            owner_user=owner, country_id="45", city_id="149", address="Calle 1", mobile="+573001234567",
        )
        CompanyProviderLink.objects.create(
            company=company, environment="sandbox",
            provider_status=CompanyProviderLink.STATUS_REMOTE_NOT_FOUND,
        )

        self.service.archive_company(company)

        company.refresh_from_db()
        owner.refresh_from_db()
        self.assertEqual(company.local_status, Company.LOCAL_ARCHIVED)
        self.assertIsNotNone(company.archived_at)
        self.assertFalse(owner.is_active)

    def test_has_valid_email_domain_rejects_reserved_domains_like_example_com(self):
        from .services import has_valid_email_domain

        self.assertFalse(has_valid_email_domain("qa@example.com"))
        self.assertFalse(has_valid_email_domain("qa@pruebas.example.com"))
        self.assertFalse(has_valid_email_domain("qa@localhost"))
        with patch("apps.companies.services._query_mx_records", return_value=True):
            self.assertTrue(has_valid_email_domain("qa@gmail.com"))
        with patch("apps.companies.services._query_mx_records", return_value=False):
            self.assertFalse(has_valid_email_domain("qa@sin-mx.invalid-domain.co"))

    @patch("apps.companies.services.write_audit_log")
    @patch.object(MatiasCompanyClient, "get_company")
    @patch.object(MatiasCompanyClient, "update_company")
    @patch.object(MatiasCompanyClient, "enable_company")
    @patch.object(MatiasCompanyClient, "create_company")
    @patch.object(MatiasCompanyClient, "list_companies")
    def test_create_restores_and_updates_archived_company_and_disabled_matias_customer(
        self, list_mock, create_mock, enable_mock, update_mock, get_mock, _audit_mock
    ):
        from django.utils import timezone
        from .serializers import CompanyCreateSerializer

        old_owner = User.objects.create_user(email="archived@gmail.com", full_name="Old Name", is_active=False)
        archived_company = Company.objects.create(
            environment="sandbox", legal_name="OLD SAS", nit="900555666",
            email="archived@gmail.com", owner_first_name="Old", owner_last_name="Owner",
            owner_user=old_owner, country_id="45", city_id="149", address="Old dir",
            mobile="+573001112233", local_status=Company.LOCAL_ARCHIVED, archived_at=timezone.now(),
        )
        list_mock.side_effect = [
            {"ok": True, "status_code": 200, "data": {"success": True, "dataRecords": {"data": []}}},
            {"ok": True, "status_code": 200, "data": {"success": True, "dataRecords": {"data": [
                {"uuid": "matias-archived-uuid", "id": 55, "company_name": "OLD SAS", "dni": "900555666", "email": "archived@gmail.com", "active": 0}
            ]}}},
        ]
        enable_mock.return_value = {"ok": True, "status_code": 200, "data": {"success": True}}
        update_mock.return_value = {"ok": True, "status_code": 200, "data": {"success": True}}
        get_mock.return_value = {"ok": True, "status_code": 200, "data": {"uuid": "matias-archived-uuid", "id": 55, "company_name": "NEW RESTORED SAS", "dni": "900555666", "email": "archived@gmail.com", "active": 1}}

        data = {
            "request_id": "restore-archived-1",
            "nit": "900555666", "email": "archived@gmail.com", "company_name": "New Restored SAS",
            "trade_name": "Restored Express", "first_name": "Nuevo", "last_name": "Titular",
            "password": "SafePassword123!", "password_confirmation": "SafePassword123!",
            "country_id": "45", "city_id": "149", "identity_document_id": "3",
            "organization_type_id": "2", "accounting_regime_id": "49", "fiscal_regime_id": "5",
            "address": "Nueva Dir 123", "mobile": "+573009998877", "phone": "",
        }
        serializer = CompanyCreateSerializer(data=data)
        mock_catalogs = {
            "countries": [{"id": 45, "country_name": "Colombia"}],
            "departments": [],
            "cities": [{"id": 149, "name_city": "Bogota"}],
            "identity_documents": [{"id": 3, "code": "31"}],
            "organization_types": [{"id": 2, "code": "2"}],
            "accounting_regimes": [{"id": 49, "code": "49"}],
            "fiscal_regimes": [{"id": 5, "code": "R-99-PN"}],
        }
        with patch("apps.companies.serializers.has_valid_email_domain", return_value=True), patch(
            "apps.companies.serializers.fetch_catalogs", return_value=mock_catalogs
        ):
            self.assertTrue(serializer.is_valid(), serializer.errors)

        from .services import CompanyRestoreConfirmationRequired

        with self.assertRaises(CompanyRestoreConfirmationRequired) as ctx:
            self.service.create_company(data=serializer.validated_data, request_id="restore-archived-1")
        self.assertEqual(ctx.exception.payload["code"], "RESTORE_CONFIRMATION_REQUIRED")
        self.assertEqual(ctx.exception.payload["existing_name"], "OLD SAS")

        list_mock.side_effect = [
            {"ok": True, "status_code": 200, "data": {"success": True, "dataRecords": {"data": []}}},
            {"ok": True, "status_code": 200, "data": {"success": True, "dataRecords": {"data": [
                {"uuid": "matias-archived-uuid", "id": 55, "company_name": "OLD SAS", "dni": "900555666", "email": "archived@gmail.com", "active": 0}
            ]}}},
        ]
        restored = self.service.create_company(
            data={**serializer.validated_data, "confirm_restore": True},
            request_id="restore-archived-1",
        )

        self.assertEqual(restored.pk, archived_company.pk)
        self.assertIsNone(restored.archived_at)
        self.assertEqual(restored.local_status, Company.LOCAL_ACTIVE)
        self.assertEqual(restored.legal_name, "New Restored SAS")
        old_owner.refresh_from_db()
        self.assertTrue(old_owner.is_active)
        create_mock.assert_not_called()
        enable_mock.assert_called_once_with(client_uuid="matias-archived-uuid")
        update_mock.assert_called_once()
        self.assertIn("records", update_mock.call_args.kwargs["payload"])


class PublicClientRegistrationTests(TestCase):
    def setUp(self):
        from apps.dian.models import MatiasCatalogSync

        self.connection = MatiasConnection.objects.create(
            environment=MatiasConnection.ENVIRONMENT_SANDBOX,
            base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
            parent_company_uuid="parent-uuid",
            encrypted_access_token=encrypt_secret("test-pat"),
            enabled=True,
            operational_status=MatiasConnection.OP_READY,
        )
        for endpoint, rows in (
            ("/countries", [{"id": 45, "country_name": "Colombia", "abbreviation_A2": "CO"}]),
            ("/departments", [{"id": 11, "name_department": "Bogotá D.C."}]),
            ("/cities", [{"id": 149, "name_city": "Bogotá", "department_id": 11}]),
            ("/identity-documents", [{"id": 6, "code": "31", "abbreviation": "NIT", "document_name": "NIT"}]),
            ("/organization-type", [{"id": 1, "code": "1", "name": "Persona Jurídica"}]),
            ("/accounting-regime", [{"id": 1, "code": "48", "name": "Responsable de IVA"}]),
            ("/fiscal-regime", [{"id": 5, "code": "R-99-PN", "name": "No aplica"}]),
        ):
            MatiasCatalogSync.objects.create(
                connection=self.connection,
                catalog_name=endpoint.strip("/"),
                endpoint=endpoint,
                catalog_data=rows,
                status=MatiasConnection.CATALOGS_SYNCED,
                records_count=len(rows),
            )

    def _valid_payload(self, **overrides):
        data = {
            "request_id": "pub-reg-test-0001",
            "company_name": "Comercializadora Andina SAS",
            "trade_name": "Andina Shop",
            "nit": "900777888",
            "identity_document_id": "6",
            "identity_document_code": "31",
            "identity_document_name": "NIT",
            "verification_digit": "7",
            "organization_type_id": "1",
            "organization_type_code": "1",
            "organization_type_name": "Persona Jurídica",
            "accounting_regime_id": "1",
            "accounting_regime_code": "48",
            "accounting_regime_name": "Responsable de IVA",
            "fiscal_regime_id": "5",
            "fiscal_regime_code": "R-99-PN",
            "fiscal_regime_name": "No aplica",
            "email": "registro.publico@andina.co",
            "first_name": "Laura",
            "last_name": "Ramírez",
            "country_id": "45",
            "department_id": "11",
            "city_id": "149",
            "address": "Calle 100 # 15-20",
            "mobile": "+573001234567",
            "phone": "+576017654321",
            "password": "ClaveSegura#2026",
            "password_confirmation": "ClaveSegura#2026",
            "accepted_terms": True,
        }
        data.update(overrides)
        return data

    def test_public_catalogs_and_identity_check_endpoints(self):
        cat_res = self.client.get("/api/public/client-registration/catalogs/")
        self.assertEqual(cat_res.status_code, 200)
        self.assertEqual(len(cat_res.data["countries"]), 1)
        self.assertEqual(len(cat_res.data["identity_documents"]), 1)

        with patch("apps.companies.public_registration.has_valid_email_domain", return_value=True):
            chk = self.client.get(
                "/api/public/client-registration/identity-check/",
                {"nit": "900777888", "email": "nuevo@andina.co"},
            )
        self.assertEqual(chk.status_code, 200)
        self.assertFalse(chk.data["nit_exists"])
        self.assertFalse(chk.data["email_exists"])
        self.assertTrue(chk.data["email_domain_valid"])

    @patch("apps.companies.public_registration.send_mail")
    @patch("apps.companies.public_registration.has_valid_email_domain", return_value=True)
    def test_public_registration_creates_account_and_sends_welcome_email(self, _dns_mock, mail_mock):
        # Also verify stale Authorization headers do not break public registration.
        res = self.client.post(
            "/api/public/client-registration/",
            self._valid_payload(tenant_id=9999, confirm_restore=True),
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer invalid-stale-token",
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertTrue(res.data["email_sent"])
        self.assertEqual(res.data["legal_name"], "COMERCIALIZADORA ANDINA SAS")
        self.assertEqual(res.data["email"], "registro.publico@andina.co")
        self.assertNotIn("password", res.data)

        company = Company.objects.get(nit="900777888")
        self.assertEqual(company.legal_name, "COMERCIALIZADORA ANDINA SAS")
        self.assertEqual(company.onboarding_status, Company.ONBOARDING_COMPANY_REGISTERED)
        self.assertIn("Registro público autónomo", company.notes)
        self.assertIsNotNone(company.tenant_id)
        self.assertIsNotNone(company.owner_user_id)
        self.assertTrue(company.owner_user.check_password("ClaveSegura#2026"))
        self.assertTrue(company.owner_user.is_active)
        self.assertEqual(company.owner_user.admin_role, User.ROLE_COMPANY)

        link = company.provider_links.get(provider=CompanyProviderLink.PROVIDER_MATIAS)
        self.assertEqual(link.provider_status, CompanyProviderLink.STATUS_PENDING_CREATION)

        # Welcome email sent without plaintext password
        mail_mock.assert_called_once()
        subject, text_body, _from, recipients = mail_mock.call_args.args[:4]
        html_body = mail_mock.call_args.kwargs["html_message"]
        self.assertEqual(recipients, ["registro.publico@andina.co"])
        self.assertIn("creada exitosamente", subject.lower())
        self.assertIn(company.owner_user.username, text_body)
        self.assertIn(company.owner_user.username, html_body)
        self.assertNotIn("ClaveSegura#2026", text_body)
        self.assertNotIn("ClaveSegura#2026", html_body)

        # Idempotent retry returns 200 without duplicating or sending a second email
        retry = self.client.post(
            "/api/public/client-registration/",
            self._valid_payload(),
            content_type="application/json",
        )
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertEqual(retry.data["id"], str(company.id))
        self.assertEqual(mail_mock.call_count, 1)

        # Different request_id with same NIT is rejected
        dup = self.client.post(
            "/api/public/client-registration/",
            self._valid_payload(request_id="pub-reg-test-0002", email="otro@andina.co"),
            content_type="application/json",
        )
        self.assertEqual(dup.status_code, 400)
        self.assertIn("nit", dup.data)

    @patch("apps.companies.public_registration.send_mail", side_effect=RuntimeError("SMTP down"))
    @patch("apps.companies.public_registration.has_valid_email_domain", return_value=True)
    def test_public_registration_succeeds_even_if_email_fails_and_rejects_honeypot(self, _dns_mock, _mail_mock):
        bot = self.client.post(
            "/api/public/client-registration/",
            self._valid_payload(request_id="pub-reg-bot-0001", website="https://spam.invalid"),
            content_type="application/json",
        )
        self.assertEqual(bot.status_code, 400)
        self.assertIn("website", bot.data)

        res = self.client.post(
            "/api/public/client-registration/",
            self._valid_payload(request_id="pub-reg-smtp-0001", nit="900888999", email="smtp.test@andina.co"),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertFalse(res.data["email_sent"])
        self.assertTrue(Company.objects.filter(nit="900888999").exists())
