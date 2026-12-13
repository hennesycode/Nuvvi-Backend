from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.audit.models import AuditLog
from apps.companies.models import Company, CompanyProviderLink
from apps.dian.acquirer import lookup_acquirer
from apps.dian.matias_service import encrypt_secret
from apps.dian.models import MatiasCatalogSync, MatiasConnection
from apps.tenants.models import Tenant, TenantUser

from .models import SalesInvoice


def make_company(*, name="Empresa", environment="production", owner=None):
    tenant = Tenant.objects.create(name=f"Tenant {name}")
    company = Company.objects.create(
        tenant=tenant,
        environment=environment,
        legal_name=name,
        nit=f"NIT-{name}",
        email=f"{name.lower()}@example.com",
        owner_first_name="A",
        owner_last_name="B",
        owner_user=owner,
        country_id="1",
        city_id="1",
        address="Calle 1",
        mobile="3000000000",
    )
    return company


def ok_response(data):
    return {
        "ok": True,
        "status_code": 200,
        "headers": {},
        "data": data,
        "response_time_ms": 120,
        "error": "",
        "endpoint": "/acquirer",
        "url": "",
        "content_type": "application/json",
    }


def error_response(status_code, data=None, error_type=None):
    return {
        "ok": False,
        "status_code": status_code,
        "headers": {},
        "data": data or {},
        "response_time_ms": 40,
        "error": "provider error",
        "error_type": error_type,
        "endpoint": "/acquirer",
        "url": "",
        "content_type": "application/json",
    }


class AcquirerAdapterTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="acquirer@example.com", password="x", full_name="QA")
        self.company = make_company(owner=self.user)
        self.connection, _ = MatiasConnection.objects.get_or_create(
            environment=MatiasConnection.ENVIRONMENT_PRODUCTION,
            defaults={"name": "MATIAS_PRODUCTION"},
        )
        self.connection.base_url = "https://prod.example.com/api/ubl2.1"
        self.connection.enabled = True
        self.connection.encrypted_access_token = encrypt_secret("token")
        self.connection.token_expires_at = timezone.now() + timedelta(days=1)
        self.connection.save()
        MatiasCatalogSync.objects.create(
            connection=self.connection,
            endpoint="/identity-documents",
            catalog_name="Tipos de identificación",
            catalog_data=[{"id": 1, "code": "13", "document_name": "Cédula de ciudadanía"}],
        )
        CompanyProviderLink.objects.create(
            company=self.company,
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            environment="production",
            matias_client_uuid="client-uuid-1",
        )

    def test_found_maps_only_allowed_fields(self):
        payload = {
            "content": {"ReceiverName": "CLIENTE SAS", "ReceiverEmail": "cliente@example.com", "StatusCode": "200"},
            "customer": {"company_name": "CLIENTE SAS", "email": "cliente@example.com", "dni": "123456", "country_id": 45, "city_id": 149, "identity_document_id": 1},
        }
        with patch("apps.dian.acquirer.matias_request", return_value=ok_response(payload)) as request:
            result = lookup_acquirer(
                company=self.company, identity_document_id="1", identification_number="123456"
            )
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["data"]["company_name"], "CLIENTE SAS")
        self.assertEqual(result["data"]["dni"], "123456")
        self.assertNotIn("id", result["data"])
        self.assertEqual(request.call_args.args[1].split("?")[0], "/acquirer")
        self.assertIn("identificationType=13", request.call_args.args[1])
        self.assertIn("client_uuid=client-uuid-1", request.call_args.args[1])

    def test_partial_and_mismatch(self):
        partial = {"content": {"ReceiverName": "CLIENTE"}, "customer": {"dni": "123456"}}
        with patch("apps.dian.acquirer.matias_request", return_value=ok_response(partial)):
            result = lookup_acquirer(company=self.company, identity_document_id="1", identification_number="123456")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["data"]["company_name"], "CLIENTE")
        mismatch = {"content": {}, "customer": {"company_name": "OTRO", "dni": "999999"}}
        with patch("apps.dian.acquirer.matias_request", return_value=ok_response(mismatch)):
            result = lookup_acquirer(company=self.company, identity_document_id="1", identification_number="123456")
        self.assertEqual(result["status"], "mismatch")
        self.assertEqual(result["data"], {})

    def test_provider_errors_are_normalized(self):
        cases = [
            (403, {"error_code": "NOT_AVAILABLE_IN_SANDBOX"}, "sandbox_unavailable"),
            (404, {"error_code": "ACQUIRER_NOT_FOUND"}, "not_found"),
            (422, {"message": "Número inválido"}, "invalid"),
            (429, {}, "rate_limited"),
            (502, {"error_code": "DIAN_UPSTREAM_ERROR"}, "upstream_error"),
            (503, {"error_code": "DIAN_UNAVAILABLE"}, "unavailable"),
            (504, {}, "timeout"),
        ]
        for status_code, data, expected in cases:
            with self.subTest(status_code=status_code), patch(
                "apps.dian.acquirer.matias_request", return_value=error_response(status_code, data)
            ):
                result = lookup_acquirer(
                    company=self.company, identity_document_id="1", identification_number="123456"
                )
                self.assertEqual(result["status"], expected)
        with patch(
            "apps.dian.acquirer.matias_request",
            return_value=error_response(0, {}, error_type="TIMEOUT"),
        ):
            self.assertEqual(
                lookup_acquirer(company=self.company, identity_document_id="1", identification_number="123456")["status"],
                "timeout",
            )

    def test_invalid_number_does_not_call_provider(self):
        with patch("apps.dian.acquirer.matias_request") as request:
            result = lookup_acquirer(
                company=self.company, identity_document_id="1", identification_number="123-456"
            )
        self.assertEqual(result["status"], "invalid")
        request.assert_not_called()

    def test_sandbox_short_circuits(self):
        sandbox = make_company(name="Sandbox", environment="sandbox", owner=self.user)
        with patch("apps.dian.acquirer.matias_request") as request:
            result = lookup_acquirer(
                company=sandbox, identity_document_id="1", identification_number="123456"
            )
        self.assertEqual(result["status"], "sandbox_unavailable")
        request.assert_not_called()

    def test_audit_redacts_raw_identification(self):
        payload = {"content": {"ReceiverName": "CLIENTE"}, "customer": {"dni": "123456"}}
        with patch("apps.dian.acquirer.matias_request", return_value=ok_response(payload)):
            lookup_acquirer(company=self.company, identity_document_id="1", identification_number="123456")
        log = AuditLog.objects.filter(
            tenant=self.company.tenant, action="consulta_adquiriente_dian"
        ).latest("created_at")
        metadata_text = str(log.metadata)
        self.assertNotIn("123456", metadata_text)
        self.assertIn("identification_hash", log.metadata)
        self.assertEqual(log.metadata["identity_document_code"], "13")

    def test_missing_link_and_connection(self):
        link = CompanyProviderLink.objects.get(company=self.company)
        link.matias_client_uuid = ""
        link.save(update_fields=["matias_client_uuid"])
        with patch("apps.dian.acquirer.matias_request") as request:
            result = lookup_acquirer(
                company=self.company, identity_document_id="1", identification_number="123456"
            )
        self.assertEqual(result["status"], "not_configured")
        request.assert_not_called()
        link.matias_client_uuid = "client-uuid-1"
        link.save(update_fields=["matias_client_uuid"])
        self.connection.enabled = False
        self.connection.save(update_fields=["enabled"])
        result = lookup_acquirer(company=self.company, identity_document_id="1", identification_number="123456")
        self.assertEqual(result["status"], "not_configured")


class InvoiceApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="owner@invoice.test", password="x", full_name="Owner")
        self.company = make_company(name="Factura", owner=self.user)
        TenantUser.objects.create(tenant=self.company.tenant, user=self.user, role=TenantUser.Role.OWNER)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_summary_and_empty_list(self):
        response = self.client.get("/api/invoicing/summary/", {"company_id": self.company.pk})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["billed_today"], "0.00")
        self.assertEqual(response.data["drafts"], 0)
        self.assertEqual(self.client.get("/api/invoicing/invoices/", {"company_id": self.company.pk}).data["count"], 0)

    def test_summary_aggregates_real_documents(self):
        now = timezone.now()
        base = dict(company=self.company, customer_name="Cliente", customer_dni="123", currency="COP")
        SalesInvoice.objects.create(**base, status="validated", total=Decimal("100.50"), issued_at=now)
        SalesInvoice.objects.create(**base, status="validated", total=Decimal("50.25"), issued_at=now)
        SalesInvoice.objects.create(**base, status="draft")
        SalesInvoice.objects.create(**base, status="pending")
        SalesInvoice.objects.create(**base, status="rejected")
        response = self.client.get("/api/invoicing/summary/", {"company_id": self.company.pk})
        self.assertEqual(response.data["billed_today"], "150.75")
        self.assertEqual(response.data["billed_month"], "150.75")
        self.assertEqual(response.data["drafts"], 1)
        self.assertEqual(response.data["pending"], 1)
        self.assertEqual(response.data["rejected"], 1)
        self.assertEqual(response.data["validated_total"], 2)

    def test_acquirer_endpoint_requires_role_and_uses_company(self):
        reader = User.objects.create_user(email="reader@invoice.test", password="x", full_name="Reader")
        TenantUser.objects.create(tenant=self.company.tenant, user=reader, role=TenantUser.Role.READONLY)
        client = APIClient()
        client.force_authenticate(reader)
        self.assertEqual(
            client.get(
                "/api/invoicing/acquirer/",
                {"company_id": self.company.pk, "identity_document_id": "1", "identification_number": "123456"},
            ).status_code,
            403,
        )
        with patch("apps.invoicing.views.lookup_acquirer", return_value={"status": "found", "message": "ok", "data": {}, "warnings": [], "provider_code": "", "http_status": 200, "response_time_ms": 1}) as lookup:
            response = self.client.get(
                "/api/invoicing/acquirer/",
                {"company_id": self.company.pk, "identity_document_id": "1", "identification_number": "123456"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "found")
        lookup.assert_called_once()
        other = make_company(name="Otra")
        denied = self.client.get(
            "/api/invoicing/acquirer/",
            {"company_id": other.pk, "identity_document_id": "1", "identification_number": "123456"},
        )
        self.assertEqual(denied.status_code, 403)

    def test_acquirer_validates_required_parameters(self):
        response = self.client.get("/api/invoicing/acquirer/", {"company_id": self.company.pk})
        self.assertEqual(response.status_code, 400)
        self.assertIn("identity_document_id", response.data)
