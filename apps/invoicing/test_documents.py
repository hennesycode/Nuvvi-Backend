import json
import tempfile
import shutil
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.companies.models import CompanyProviderLink
from apps.invoicing import branding
from apps.invoicing.documents import (
    DocumentError,
    document_availability,
    read_document_token,
    recover_invoice_documents,
    sign_document_token,
    store_document,
)
from apps.invoicing.emission import emission_enabled_for
from apps.invoicing.models import InvoiceDocument, InvoiceEmissionAttempt, SalesInvoice
from apps.invoicing.notifications import create_delivery, normalize_recipients, send_delivery
from apps.tenants.models import TenantUser

from .test_fiscal import configure_connection, make_catalog, make_company


def _json_response(payload, status_code=200):
    return {
        "ok": 200 <= status_code < 300,
        "status_code": status_code,
        "content_type": "application/json",
        "content": json.dumps(payload).encode("utf-8"),
        "error": "",
    }


class DocumentPipelineTests(TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.override = override_settings(DOCUMENTS_LOCAL_ROOT=self.tmpdir)
        self.override.enable()
        configure_connection()
        self.user = User.objects.create_user(email="docs@test.local", password="x", full_name="Docs")
        self.company = make_company(name="Docs", owner=self.user)
        TenantUser.objects.create(tenant=self.company.tenant, user=self.user, role=TenantUser.Role.OWNER)
        CompanyProviderLink.objects.create(
            company=self.company,
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            environment="sandbox",
            matias_client_uuid="client-docs",
        )
        self.catalog = make_catalog(self.company)
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.invoice = self._validated_invoice()
        self.other_user = User.objects.create_user(email="other@test.local", password="x", full_name="Other")
        self.other_company = make_company(name="Other", owner=self.other_user)
        TenantUser.objects.create(tenant=self.other_company.tenant, user=self.other_user, role=TenantUser.Role.OWNER)

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _validated_invoice(self):
        response = self.client.post(
            "/api/invoicing/invoices/",
            {
                "customer": {
                    "company_name": "Cliente Docs",
                    "dni": "900777888",
                    "email": "cliente@example.com",
                    "identity_document_id": "3",
                    "country_id": "45",
                    "city_id": "149",
                    "postal_code": "110111",
                },
                "warehouse_id": self.catalog["warehouse"].id,
                "location_id": self.catalog["location"].id,
                "lines": [{"variant_id": self.catalog["variant"].id, "quantity": "1"}],
            },
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.pk),
        )
        assert response.status_code == 201, response.data
        invoice = SalesInvoice.objects.get(pk=response.data["id"])
        SalesInvoice.objects.filter(pk=invoice.pk).update(
            status=SalesInvoice.STATUS_VALIDATED,
            fiscal_number="FEV9001",
            number="FEV9001",
            prefix="",
            cufe="CUFE-9001",
            issued_at=timezone.now(),
            validated_at=timezone.now(),
        )
        invoice.refresh_from_db()
        return invoice

    def test_store_document_is_idempotent_and_versions_new_content(self):
        first, created = store_document(self.invoice, InvoiceDocument.TYPE_PDF, b"%PDF-1.4 first", name="f.pdf")
        self.assertTrue(created)
        self.assertEqual(first.version, 1)
        self.assertEqual(first.integrity_status, InvoiceDocument.INTEGRITY_OK)
        self.assertEqual(len(first.sha256), 64)
        same, created_again = store_document(self.invoice, InvoiceDocument.TYPE_PDF, b"%PDF-1.4 first", name="f.pdf")
        self.assertFalse(created_again)
        self.assertEqual(same.pk, first.pk)
        newer, created_new = store_document(self.invoice, InvoiceDocument.TYPE_PDF, b"%PDF-1.4 second", name="f.pdf")
        self.assertTrue(created_new)
        self.assertEqual(newer.version, 2)
        self.assertNotEqual(newer.sha256, first.sha256)

    def test_signed_token_roundtrip_and_tamper(self):
        document, _ = store_document(self.invoice, InvoiceDocument.TYPE_PDF, b"%PDF-1.4 token", name="t.pdf")
        token = sign_document_token(document)
        self.assertEqual(read_document_token(token), str(document.pk))
        with self.assertRaises(DocumentError):
            read_document_token(token + "x")

    def test_file_view_serves_signed_document_and_blocks_cross_tenant(self):
        document, _ = store_document(self.invoice, InvoiceDocument.TYPE_PDF, b"%PDF-1.4 view", name="view.pdf")
        token = sign_document_token(document)
        response = self.client.get(f"/api/invoicing/documents/{document.pk}/file/?token={token}&inline=1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"%PDF-1.4 view")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertIn("inline", response["Content-Disposition"])
        anonymous = APIClient()
        denied = anonymous.get(f"/api/invoicing/documents/{document.pk}/file/")
        self.assertEqual(denied.status_code, 403)
        self.client.force_authenticate(self.other_user)
        cross = self.client.get(
            f"/api/invoicing/documents/{document.pk}/file/",
            HTTP_X_COMPANY_ID=str(self.other_company.pk),
        )
        self.assertEqual(cross.status_code, 403)

    def test_recovery_is_skipped_for_simulated_documents(self):
        InvoiceEmissionAttempt.objects.create(
            invoice=self.invoice,
            company=self.company,
            environment="sandbox",
            document_uuid=uuid.uuid4(),
            status=InvoiceEmissionAttempt.STATUS_VALIDATED,
            simulated=True,
        )
        result = recover_invoice_documents(self.invoice)
        self.assertTrue(result["simulated"])
        self.assertFalse(self.invoice.documents.exists())

    @patch("apps.invoicing.documents._download_external")
    @patch("apps.invoicing.documents._raw_request")
    def test_recovery_parses_and_stores_pdf_xml_and_attached(self, raw_request, download):
        def fake_raw(connection, endpoint, **kwargs):
            if "/documents/pdf/" in endpoint:
                return _json_response(
                    {"success": True, "pdf": {"path": "https://sandbox-api.matias-api.com/api/ubl2.1/files/f.pdf", "outputName": "f.pdf"}}
                )
            if "/documents/xml/" in endpoint:
                return {"ok": True, "status_code": 200, "content_type": "application/xml", "content": b"<Invoice/>", "error": ""}
            if "/documents/attached/" in endpoint:
                return {"ok": True, "status_code": 200, "content_type": "application/zip", "content": b"PK\x03\x04zip", "error": ""}
            return {"ok": False, "status_code": 404, "content_type": "", "content": b"", "error": "not found"}

        raw_request.side_effect = fake_raw
        download.return_value = (b"%PDF-1.4 recovered", "application/pdf")
        result = recover_invoice_documents(self.invoice)
        self.assertFalse(result["simulated"])
        types = set(self.invoice.documents.values_list("document_type", flat=True))
        self.assertEqual(types, {"pdf", "xml", "attached_document"})
        pdf = self.invoice.documents.get(document_type="pdf")
        self.assertEqual(pdf.mime_type, "application/pdf")
        self.assertEqual(document_availability(self.invoice)["pdf"]["available"], True)

    @patch("apps.invoicing.documents._raw_request", return_value={"ok": False, "status_code": 502, "content_type": "", "content": b"", "error": "down"})
    def test_recovery_failure_does_not_change_fiscal_status(self, _raw):
        recover_invoice_documents(self.invoice)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, SalesInvoice.STATUS_VALIDATED)
        self.assertTrue(self.invoice.documents.filter(document_type="pdf").exists())

    def test_documents_and_detail_endpoints_are_tenant_scoped(self):
        store_document(self.invoice, InvoiceDocument.TYPE_PDF, b"%PDF-1.4 list", name="list.pdf")
        response = self.client.get(
            f"/api/invoicing/invoices/{self.invoice.pk}/documents/", HTTP_X_COMPANY_ID=str(self.company.pk)
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["availability"]["pdf"]["available"], True)
        detail = self.client.get(
            f"/api/invoicing/invoices/{self.invoice.pk}/detail/", HTTP_X_COMPANY_ID=str(self.company.pk)
        )
        self.assertEqual(detail.status_code, 200)
        self.assertIn("activity", detail.data)
        self.client.force_authenticate(self.other_user)
        cross = self.client.get(
            f"/api/invoicing/invoices/{self.invoice.pk}/detail/", HTTP_X_COMPANY_ID=str(self.other_company.pk)
        )
        self.assertEqual(cross.status_code, 404)


class EmailDeliveryTests(DocumentPipelineTests):
    def test_recipient_validation(self):
        self.assertEqual(normalize_recipients("A@B.com, c@d.com"), ["a@b.com", "c@d.com"])
        with self.assertRaises(DocumentError):
            normalize_recipients("not-an-email")

    def test_delivery_is_idempotent_and_sent_once(self):
        delivery, created = create_delivery(self.invoice, ["a@b.com"], actor=self.user)
        self.assertTrue(created)
        with patch("apps.invoicing.notifications._provider_send", return_value=("sent", "TRACK-1", "")) as provider:
            sent = send_delivery(delivery.pk)
        self.assertEqual(sent.status, "sent")
        provider.assert_called_once()
        again, created_again = create_delivery(self.invoice, ["a@b.com"], actor=self.user)
        self.assertFalse(created_again)
        self.assertEqual(again.pk, delivery.pk)

    def test_uncertain_delivery_is_not_resent(self):
        delivery, _ = create_delivery(self.invoice, ["u@b.com"], actor=self.user, force=True)
        with patch("apps.invoicing.notifications._provider_send", return_value=("uncertain", "", "timeout")):
            result = send_delivery(delivery.pk)
        self.assertEqual(result.status, "uncertain")
        with patch("apps.invoicing.notifications._provider_send") as provider:
            send_delivery(delivery.pk)
        provider.assert_not_called()

    def test_send_email_endpoint_creates_delivery(self):
        response = self.client.post(
            f"/api/invoicing/invoices/{self.invoice.pk}/send-email/",
            {"email": "cliente@example.com"},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.pk),
        )
        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.data["created"])
        self.assertEqual(response.data["delivery"]["status"], "pending")


class BrandingAndMembershipTests(TestCase):
    def setUp(self):
        configure_connection()
        self.user = User.objects.create_user(email="admin@test.local", password="x", full_name="Admin", is_staff=True)
        self.company = make_company(name="Brand", owner=self.user)

    def test_save_branding_validates_colors_and_persists(self):
        with patch("apps.invoicing.branding._raw_request", return_value=_json_response({"success": True})):
            record = branding.save_branding(
                "sandbox",
                "INVOICE",
                {"properties": {"primary_color": "#123456"}, "greeting_text": "Hola", "is_active": True},
                actor=self.user,
            )
        self.assertEqual(record.configuration["properties"]["primary_color"], "#123456")
        self.assertTrue(record.is_active)
        with self.assertRaises(DocumentError):
            branding.save_branding("sandbox", "INVOICE", {"properties": {"primary_color": "azul"}}, actor=self.user)

    def test_membership_summary_parses_consumption(self):
        payload = {"data": {"plan_name": "Pro", "is_unlimited": False, "limit": 10, "consumed": 3}}
        with patch("apps.invoicing.branding._raw_request", return_value=_json_response(payload)):
            data = branding.membership_summary("sandbox")
        self.assertTrue(data["available"])
        self.assertEqual(data["summary"]["limit"], 10)
        self.assertEqual(data["summary"]["consumed"], 3)

    def test_platform_branding_requires_staff(self):
        normal = User.objects.create_user(email="normal@test.local", password="x", full_name="Normal")
        client = APIClient()
        client.force_authenticate(normal)
        response = client.get("/api/invoicing/branding/email/")
        self.assertEqual(response.status_code, 403)
        staff = APIClient()
        staff.force_authenticate(self.user)
        with patch("apps.invoicing.branding._raw_request", return_value=_json_response({"dataRecords": {"data": []}})):
            allowed = staff.get("/api/invoicing/branding/email/?environment=sandbox")
        self.assertEqual(allowed.status_code, 200)


class EmissionGateTests(TestCase):
    def test_sandbox_and_production_gates_are_separate(self):
        company = make_company(name="Gate")
        with override_settings(MATIAS_INVOICE_EMISSION_ENABLED=True, MATIAS_PRODUCTION_EMISSION_ENABLED=False):
            company.environment = "sandbox"
            self.assertTrue(emission_enabled_for(company))
            company.environment = "production"
            self.assertFalse(emission_enabled_for(company))
        with override_settings(MATIAS_INVOICE_EMISSION_ENABLED=False, MATIAS_SANDBOX_EMISSION_ENABLED=True):
            company.environment = "sandbox"
            self.assertTrue(emission_enabled_for(company))
            company.environment = "production"
            self.assertFalse(emission_enabled_for(company))
        with override_settings(MATIAS_INVOICE_EMISSION_ENABLED=True, MATIAS_PRODUCTION_EMISSION_ENABLED=True):
            company.environment = "production"
            self.assertTrue(emission_enabled_for(company))
