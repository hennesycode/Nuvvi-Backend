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

    @override_settings(NUVVI_PDF_ENGINE_ENABLED=False)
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
        self.assertEqual(types, {"pdf", "xml", "attached_document", "zip"})
        pdf = self.invoice.documents.get(document_type="pdf")
        self.assertEqual(pdf.mime_type, "application/pdf")
        self.assertEqual(document_availability(self.invoice)["pdf"]["available"], True)
        self.assertEqual(document_availability(self.invoice)["zip"]["available"], True)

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


    def test_pdf_fixture_is_valid_multipage_and_served(self):
        from pathlib import Path

        fixture = Path(__file__).resolve().parent / "testdata" / "demo-invoice.pdf"
        content = fixture.read_bytes()
        self.assertTrue(content.startswith(b"%PDF-"))
        self.assertTrue(content.rstrip().endswith(b"%%EOF"))
        self.assertGreaterEqual(content.count(b"/Type /Page"), 2)
        document, created = store_document(
            self.invoice,
            InvoiceDocument.TYPE_PDF,
            content,
            name="demo-invoice.pdf",
            mime_type="application/pdf",
        )
        self.assertTrue(created)
        self.assertEqual(document.size_bytes, len(content))
        token = sign_document_token(document)
        response = self.client.get(f"/api/invoicing/documents/{document.pk}/file/?token={token}&inline=1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertEqual(response.content, content)

    def test_logo_sync_is_idempotent_and_records_remote_reference(self):
        import io

        from PIL import Image
        from apps.media.services import store_image_payload
        from apps.invoicing.branding import sync_company_logo
        from apps.invoicing.models import InvoiceVisualConfig

        buffer = io.BytesIO()
        Image.new("RGBA", (140, 70), (36, 111, 193, 255)).save(buffer, "PNG")
        asset = store_image_payload(
            company=self.company,
            payload=buffer.getvalue(),
            filename="logo.png",
            module="branding.logos",
            created_by=self.user,
            profile="logo",
        )
        success = _json_response(
            {
                "success": True,
                "message": "Imagen actualizada correctamente.",
                "dataRecords": {"full_path_image": "https://sandbox-api.matias-api.com/files/logo.png"},
            }
        )
        with patch("apps.invoicing.branding._raw_request", return_value=success) as provider:
            config, result = sync_company_logo(self.company, asset_id=str(asset.pk), actor=self.user)
        self.assertEqual(result["status"], "synced")
        self.assertEqual(config.logo_sync_status, "synced")
        self.assertEqual(config.logo_remote_ref, "https://sandbox-api.matias-api.com/files/logo.png")
        self.assertEqual(len(config.logo_sha256), 64)
        self.assertEqual(provider.call_count, 1)
        with patch("apps.invoicing.branding._raw_request") as provider_again:
            config, result = sync_company_logo(self.company, asset_id=str(asset.pk), actor=self.user)
        self.assertEqual(result["status"], "already_synced")
        provider_again.assert_not_called()
        self.assertTrue(InvoiceVisualConfig.objects.filter(company=self.company).exists())

    def test_logo_sync_failure_is_reported_without_false_synced_state(self):
        import io

        from PIL import Image
        from apps.media.services import store_image_payload
        from apps.invoicing.branding import sync_company_logo

        buffer = io.BytesIO()
        Image.new("RGBA", (90, 45), (15, 107, 82, 255)).save(buffer, "PNG")
        asset = store_image_payload(
            company=self.company,
            payload=buffer.getvalue(),
            filename="logo2.png",
            module="branding.logos",
            created_by=self.user,
            profile="logo",
        )
        failure = {"ok": False, "status_code": 401, "content_type": "application/json", "content": b'{"message":"Unauthenticated."}', "error": ""}
        with patch("apps.invoicing.branding._raw_request", return_value=failure):
            with self.assertRaises(DocumentError):
                sync_company_logo(self.company, asset_id=str(asset.pk), actor=self.user)
        self.invoice  # keep fixture touch
        from apps.invoicing.models import InvoiceVisualConfig

        config = InvoiceVisualConfig.objects.get(company=self.company)
        self.assertEqual(config.logo_sync_status, "failed")
        self.assertTrue(config.logo_sync_error)
        self.assertNotEqual(config.logo_synced_sha256, config.logo_sha256)


    def test_summary_separates_simulated_from_real_indicators(self):
        from decimal import Decimal

        InvoiceEmissionAttempt.objects.create(
            invoice=self.invoice,
            company=self.company,
            environment="sandbox",
            document_uuid=uuid.uuid4(),
            status=InvoiceEmissionAttempt.STATUS_VALIDATED,
            simulated=True,
        )
        response = self.client.get(
            f"/api/invoicing/summary/?company_id={self.company.pk}",
            HTTP_X_COMPANY_ID=str(self.company.pk),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["simulated_validated"], 1)
        self.assertEqual(Decimal(response.data["simulated_total"]), self.invoice.total)
        self.assertEqual(response.data["real_validated"], 0)
        self.assertEqual(Decimal(response.data["billed_today"]), Decimal("0"))

    def test_backup_and_restore_roundtrip(self):
        from io import StringIO

        from django.core.management import call_command
        from apps.invoicing.document_storage import get_document_storage

        content = b"%PDF-1.4\n% backup demo\n%%EOF\n"
        document, _ = store_document(self.invoice, InvoiceDocument.TYPE_PDF, content, name="backup.pdf", mime_type="application/pdf")
        backup_root = tempfile.mkdtemp()
        call_command("backup_invoice_documents", dest=backup_root, company=str(self.company.pk), stdout=StringIO())
        snapshot = next(path for path in __import__("pathlib").Path(backup_root).iterdir() if path.is_dir())
        storage = get_document_storage()
        storage.delete(document.storage_key)
        InvoiceDocument.objects.filter(pk=document.pk).delete()
        output = StringIO()
        call_command(
            "restore_invoice_documents",
            source=str(snapshot),
            restore_objects=True,
            restore_metadata=True,
            stdout=output,
        )
        restored = InvoiceDocument.objects.get(pk=document.pk)
        self.assertEqual(restored.sha256, document.sha256)
        self.assertTrue(storage.exists(restored.storage_key))
        self.assertEqual(storage.get(restored.storage_key), content)
        self.assertIn("1 objetos restaurados", output.getvalue())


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

    def test_dian_subject_and_responsive_html_template(self):
        from apps.invoicing.email_templates import build_invoice_email_content, build_invoice_email_subject

        subject = build_invoice_email_subject(self.invoice)
        self.assertIn(self.company.nit, subject)
        self.assertIn("FEV900", subject)
        self.assertIn(";01;NUVVI", subject)
        html_body, text_body = build_invoice_email_content(
            self.invoice,
            attachment_names=("FEV900.pdf", "ad_FEV900.zip"),
        )
        self.assertIn("logo-favicon-nuvvi.png", html_body)
        self.assertIn("FEV900.pdf", html_body)
        self.assertIn("ad_FEV900.zip", html_body)
        self.assertIn("FEV900", text_body)

    def test_brevo_provider_sends_with_api_key_and_attachments(self):
        from apps.invoicing.email_providers import BrevoEmailProvider, EmailAttachment, EmailMessagePayload

        provider = BrevoEmailProvider(api_key="xkeysib-test-key")
        captured = {}

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _n=-1):
                return b'{"messageId":"<brevo-msg-1@nuvvi.cloud>"}'

        def fake_urlopen(req, timeout=20):
            captured["url"] = req.full_url
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return FakeResp()

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            msg_id = provider.send(
                EmailMessagePayload(
                    to=["cliente@example.com"],
                    subject="900123456;Empresa;FEV900;01;NUVVI",
                    html_body="<p>Factura</p>",
                    text_body="Factura",
                    from_email="facturacion@nuvvi.cloud",
                    from_name="NUVVI",
                    attachments=(EmailAttachment("FEV900.pdf", b"%PDF-1.4", "application/pdf"),),
                )
            )
        self.assertEqual(msg_id, "<brevo-msg-1@nuvvi.cloud>")
        self.assertEqual(captured["url"], "https://api.brevo.com/v3/smtp/email")
        self.assertEqual(captured["headers"]["api-key"], "xkeysib-test-key")
        self.assertEqual(captured["body"]["attachment"][0]["name"], "FEV900.pdf")

    def test_matias_payload_never_requests_provider_email(self):
        from apps.invoicing.fiscal import build_payload

        payload = build_payload(
            self.invoice,
            {"resolution_number": "18760000001", "prefix": "FEV"},
            document_uuid=self.invoice.document_uuid,
            graphic_representation=True,
            send_email=True,
        )
        self.assertEqual(payload["graphic_representation"], 0)
        self.assertEqual(payload["send_email"], 0)

    def test_nuvvi_carta_pdf_html_contains_all_dian_fields(self):
        from apps.invoicing.pdf_templates import TEMPLATE_VERSION, build_invoice_pdf_html

        html = build_invoice_pdf_html(self.invoice)
        self.assertIn("Factura Electrónica de Venta", html)
        self.assertIn("FEV900", html)
        self.assertIn(self.company.nit, html)
        self.assertIn(self.invoice.cufe, html)
        self.assertIn(TEMPLATE_VERSION, html)
        self.assertIn("size: letter", html)
        self.assertIn("Software de facturación", html)
        self.assertIn("Fabricante:", html)
        self.assertIn("Maria Paula Ramirez Ortegon", html)
        self.assertIn("1006116883", html)
        self.assertNotIn("Plantilla nuvvi-carta-v2", html)
        self.assertIn("Total de líneas / ítems", html)
        self.assertIn("Valor en letras", html)
        self.assertIn("catalogo-vpfe-hab.dian.gov.co", html)
        # Cliente regular sin logo propio muestra iniciales, no el logo principal de NUVVI
        self.assertNotIn('alt="Logo NUVVI"', html)

    def test_platform_issuer_pdf_shows_nuvvi_logo_as_primary(self):
        from apps.invoicing.pdf_templates import _nuvvi_logo_data_uri, build_invoice_pdf_html

        self.company.is_platform_issuer = True
        self.company.save(update_fields=["is_platform_issuer"])
        html = build_invoice_pdf_html(self.invoice)
        self.assertIn('alt="Logo NUVVI"', html)
        self.assertIn("logo-frame-nuvvi", html)
        expected_logo = _nuvvi_logo_data_uri()
        self.assertTrue(expected_logo.startswith("data:image/png;base64,"))
        self.assertIn(expected_logo, html)

    def test_dian_zip_packages_nuvvi_pdf_and_attached_xml(self):
        import io
        import zipfile
        from apps.invoicing.documents import build_invoice_dian_zip, dian_document_filename
        from apps.invoicing.notifications import _collect_invoice_attachments

        att_buf = io.BytesIO()
        with zipfile.ZipFile(att_buf, "w") as zf:
            zf.writestr("adFEV900.xml", b"<AttachedDocument><ID>FEV900</ID></AttachedDocument>")

        pdf_doc, _ = store_document(self.invoice, InvoiceDocument.TYPE_PDF, b"%PDF-1.4 nuvvi", mime_type="application/pdf")
        store_document(self.invoice, InvoiceDocument.TYPE_ATTACHED_DOCUMENT, att_buf.getvalue(), mime_type="application/zip")

        expected_pdf = dian_document_filename(self.invoice, InvoiceDocument.TYPE_PDF)
        expected_zip = dian_document_filename(self.invoice, InvoiceDocument.TYPE_ZIP)
        self.assertTrue(expected_pdf.startswith("fv") and expected_pdf.endswith(".pdf"))
        self.assertTrue(expected_zip.startswith("z") and expected_zip.endswith(".zip"))
        self.assertEqual(pdf_doc.name, expected_pdf)

        zip_doc = build_invoice_dian_zip(self.invoice)
        self.assertIsNotNone(zip_doc)
        self.assertEqual(zip_doc.name, expected_zip)
        attachments = _collect_invoice_attachments(self.invoice)
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0].filename, expected_zip)
        with zipfile.ZipFile(io.BytesIO(attachments[0].content), "r") as zf:
            names = set(zf.namelist())
        self.assertEqual(names, {expected_pdf, "adFEV900.xml"})

    def test_recover_documents_uses_local_nuvvi_pdf_engine(self):
        with patch("apps.invoicing.pdf_renderer.render_invoice_pdf", return_value=(b"%PDF-1.4\nnuvvi", "nuvvi-carta-v1")) as pdf_mock, patch(
            "apps.invoicing.documents._fetch_xml", return_value=(b"<Invoice/>", "FEV900", "application/xml")
        ), patch(
            "apps.invoicing.documents._fetch_attached", return_value=(b"PK\x03\x04zip", "FEV900", "application/zip")
        ):
            res = recover_invoice_documents(self.invoice)
        pdf_mock.assert_called_once()
        self.assertEqual(res["documents"][0]["type"], "pdf")
        self.assertEqual(res["documents"][0]["status"], "available")
        pdf_doc = self.invoice.documents.filter(document_type="pdf").first()
        self.assertEqual(pdf_doc.source, InvoiceDocument.SOURCE_LOCAL)
        self.assertEqual(pdf_doc.provider_identifier, "nuvvi-carta-v1")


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
