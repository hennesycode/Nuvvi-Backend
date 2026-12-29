from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch
import uuid

from django.core.management import call_command
from django.test import TestCase, override_settings

from apps.accounts.models import User
from apps.companies.models import Company, CompanyProviderLink
from apps.dian.fiscal_engine import classify_matias_response, extract_matias_shipping_record
from apps.dian.models import MatiasConnection
from apps.invoicing.fiscal import build_payload
from apps.invoicing.models import (
    ElectronicNote,
    ElectronicNoteEmissionAttempt,
    ElectronicNoteLine,
    InvoiceEmissionAttempt,
    InvoiceFiscalPreparation,
    SalesInvoice,
    SalesInvoiceLine,
    SalesInvoicePayment,
)
from apps.invoicing.notes import build_note_matias_payload
from apps.invoicing.notes_emission import process_note_attempt, start_note_emission
from apps.invoicing.emission import process_attempt, reserve_resources, start_emission
from apps.radian.models import RadianCompanyConfig, RadianDocument, RadianEvent
from apps.radian.services.events import send_tacit_acceptance_034
from apps.radian.services.matias_client import RadianIntegrationError
from apps.support_documents.models import SupportAdjustmentNote, SupportDocument
from apps.support_documents.services.adjustment_notes import (
    AdjustmentNoteError,
    create_adjustment_note_draft,
    emit_adjustment_note,
)
from apps.support_documents.services.documents import build_support_zip_bytes, persist_support_response_files
from apps.support_documents.services.payloads import build_adjustment_note_payload
from apps.suppliers.models import SupplierProfile
from apps.contacts.models import CommercialContact
from apps.tenants.models import Tenant


@override_settings(
    CELERY_EAGER=False,
    MATIAS_INVOICE_EMISSION_ENABLED=True,
    INVOICE_EMISSION_SIMULATOR_ENABLED=True,
)
class FiscalEngineConsolidationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="qa052@nuvvi.co", password="Password123!")
        self.tenant = Tenant.objects.create(name="Tenant 052", status=Tenant.Status.ACTIVE)
        self.company = Company.objects.create(
            tenant=self.tenant,
            owner_user=self.user,
            legal_name="EMPRESA QA 052 SAS",
            nit="900520520",
            environment="sandbox",
        )
        self.conn = MatiasConnection.objects.create(
            environment="sandbox",
            base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
            enabled=True,
            encrypted_access_token="plain-test-token",
        )
        CompanyProviderLink.objects.create(
            company=self.company,
            environment="sandbox",
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            matias_client_uuid="client-uuid-052",
            provider_status="connected",
        )

    def test_fiscal_engine_unwraps_datarecord_shipping_history_and_warnings(self):
        raw = {
            "dataRecord": {
                "uuid": "doc-uuid-111",
                "shipping_history": {
                    "uuid": "ship-uuid-222",
                    "XmlDocumentKey": "cufe-recovered-999",
                    "prefix": "FEV",
                    "number": "15",
                    "warnings": [{"code": "ALREADY_AUTHORIZED_RECOVERED"}],
                    "response": {"IsValid": "true", "StatusCode": "00", "StatusMessage": "Autorizada"},
                },
            }
        }
        classification, code, extracted = classify_matias_response({"ok": True, "status_code": 200, "data": raw})
        self.assertEqual(classification, "accepted")
        self.assertEqual(code, "ALREADY_AUTHORIZED_RECOVERED")
        self.assertEqual(extracted["shipping_history_uuid"], "ship-uuid-222")
        self.assertEqual(extracted["cufe"], "cufe-recovered-999")
        self.assertEqual(extracted["fiscal_number"], "FEV15")

        zip_cls, _, zip_ext = classify_matias_response({"ok": True, "status_code": 200, "data": {"ZipKey": "zip-abc"}})
        self.assertEqual(zip_cls, "zip_pending")
        self.assertEqual(zip_ext["zip_key"], "zip-abc")

    @patch("apps.invoicing.emission.decrypt_secret", return_value="tok")
    @patch("apps.invoicing.emission.matias_request")
    def test_fev_patch_retry_and_type_03_skip_inventory(self, mock_req, _dec1):
        inv = SalesInvoice.objects.create(
            company=self.company,
            document_uuid=uuid.uuid4(),
            customer_name="Consumidor Final",
            customer_dni="222222222222",
            customer_snapshot={"contingency_type": "03", "contingency_prefix": "TAL", "contingency_number": "10", "skip_inventory_deduction": True},
            environment="sandbox",
            status=SalesInvoice.STATUS_PREPARED,
            quota_state="reserved",
            subtotal_gross=Decimal("10000.00"),
            subtotal_net=Decimal("10000.00"),
            tax_total=Decimal("0.00"),
            total=Decimal("10000.00"),
            created_by=self.user,
        )
        SalesInvoiceLine.objects.create(
            invoice=inv,
            position=1,
            product_name="Servicio",
            description="Servicio",
            quantity=Decimal("1.000"),
            unit_price=Decimal("10000.00"),
            net_unit_price=Decimal("10000.00"),
            gross_amount=Decimal("10000.00"),
            net_amount=Decimal("10000.00"),
            total=Decimal("10000.00"),
        )
        SalesInvoicePayment.objects.create(invoice=inv, payment_method_id=1, means_payment_id=10, value_paid=Decimal("10000.00"))
        # No debe exigir location_id cuando skip_inventory_deduction=True
        reserve_resources(inv)

        payload_03 = build_payload(inv, resolution={"resolution_number": "18760000001", "prefix": "FEV"}, document_uuid=inv.document_uuid)
        self.assertEqual(payload_03["type_document_id"], 9)
        self.assertEqual(payload_03["additional_document_reference"]["document_type_code"], "03")

        prep = InvoiceFiscalPreparation.objects.create(
            invoice=inv,
            company=self.company,
            environment="sandbox",
            invoice_version=inv.version,
            document_uuid=inv.document_uuid,
            status=InvoiceFiscalPreparation.STATUS_PREPARED,
            payload=payload_03,
        )
        mock_req.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {"uuid": "remote-fev-1", "response": {"IsValid": "false", "StatusCode": "99", "StatusMessage": "Error"}},
        }
        att1 = start_emission(inv, prep, actor=self.user)
        process_attempt(att1.pk, actor=self.user)
        inv.refresh_from_db()
        self.assertEqual(inv.status, SalesInvoice.STATUS_REJECTED)
        SalesInvoice.objects.filter(pk=inv.pk).update(quota_state="reserved")
        inv.refresh_from_db()

        mock_req.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {"uuid": "remote-fev-1", "XmlDocumentKey": "cufe-ok", "response": {"IsValid": "true", "StatusCode": "00"}},
        }
        att2 = start_emission(inv, prep, actor=self.user)
        process_attempt(att2.pk, actor=self.user)
        self.assertEqual(mock_req.call_args.kwargs["method"], "PATCH")
        self.assertIn("/auto-increment/invoices/remote-fev-1", mock_req.call_args.args[1])

    @patch("apps.invoicing.notes_emission._active_balance", return_value=MagicMock(quota=100, consumed_documents=0, committed_documents=0))
    @patch("apps.invoicing.notes_emission.decrypt_secret", return_value="tok")
    @patch("apps.invoicing.notes_emission.resolve_note_resolution", return_value={"resolution_number": "18760000002", "prefix": "NC"})
    @patch("apps.invoicing.notes_emission.matias_request")
    def test_note_preserves_uuid_and_executes_patch_on_retry(self, mock_req, _res, _dec, _bal):
        inv = SalesInvoice.objects.create(
            company=self.company,
            document_uuid=uuid.uuid4(),
            customer_name="Consumidor Final",
            customer_dni="222222222222",
            environment="sandbox",
            status=SalesInvoice.STATUS_VALIDATED,
            fiscal_number="FEV1",
            cufe="cufe-1",
            total=Decimal("10000.00"),
            created_by=self.user,
        )
        note = ElectronicNote.objects.create(
            company=self.company,
            environment="sandbox",
            note_type=ElectronicNote.TYPE_CREDIT,
            source_invoice=inv,
            source_invoice_number="FEV1",
            source_invoice_cufe="cufe-1",
            source_invoice_date=date(2026, 12, 15),
            correction_code="1",
            correction_name="Devolución",
            customer_name="Consumidor Final",
            customer_dni="222222222222",
            subtotal_gross=Decimal("10000.00"),
            subtotal_net=Decimal("10000.00"),
            total=Decimal("10000.00"),
            created_by=self.user,
        )
        ElectronicNoteLine.objects.create(
            note=note,
            position=1,
            product_name="Item",
            description="Item",
            quantity=Decimal("1"),
            unit_price=Decimal("10000.00"),
            subtotal=Decimal("10000.00"),
            total=Decimal("10000.00"),
        )
        note.number = "99"
        p = build_note_matias_payload(note, idempotency_key=str(note.id), resolution_number="18760000002")
        self.assertNotIn("document_number", p)
        self.assertNotIn("customer", p)

        mock_req.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {"uuid": "remote-nc-1", "response": {"IsValid": "false", "StatusCode": "99", "StatusMessage": "Rechazo"}},
        }
        att1 = start_note_emission(note, actor=self.user)
        process_note_attempt(att1.pk, actor=self.user)
        note.refresh_from_db()
        self.assertEqual(note.status, ElectronicNote.STATUS_REJECTED)

        mock_req.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {"uuid": "remote-nc-1", "XmlDocumentKey": "cude-ok", "response": {"IsValid": "true", "StatusCode": "00"}},
        }
        att2 = start_note_emission(note, actor=self.user)
        self.assertEqual(att1.request_payload["uuid"], att2.request_payload["uuid"])
        self.assertEqual(att1.request_payload["uuid"], str(note.id))
        process_note_attempt(att2.pk, actor=self.user)
        self.assertEqual(mock_req.call_args.kwargs["method"], "PATCH")
        self.assertIn("/auto-increment/credit-notes/remote-nc-1", mock_req.call_args.args[1])

    def test_radian_034_error_persisted_and_ds_adjustment_note_taxes_and_pdf(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        RadianCompanyConfig.objects.create(company=self.company, environment="sandbox")
        rdoc = RadianDocument.objects.create(
            company=self.company,
            environment="sandbox",
            direction=RadianDocument.DIRECTION_ISSUED,
            cufe_cude="cufe-radian-034",
            folio="FEV500",
            payment_form=RadianDocument.PAYMENT_CREDIT,
            is_credit_eligible=True,
        )
        old_032 = datetime(2026, 12, 1, 9, 0, 0, tzinfo=ZoneInfo("America/Bogota"))
        RadianEvent.objects.create(
            company=self.company,
            environment="sandbox",
            document=rdoc,
            event_code=RadianEvent.CODE_030,
            status=RadianEvent.STATUS_ACCEPTED,
            event_at=old_032,
        )
        RadianEvent.objects.create(
            company=self.company,
            environment="sandbox",
            document=rdoc,
            event_code=RadianEvent.CODE_032,
            status=RadianEvent.STATUS_ACCEPTED,
            event_at=old_032,
        )
        with patch("apps.radian.services.events.call_matias_radian", side_effect=RadianIntegrationError("Timeout", status_code=503)):
            with self.assertRaises(RadianIntegrationError):
                send_tacit_acceptance_034(self.company, rdoc)
        ev = RadianEvent.objects.get(document=rdoc, event_code=RadianEvent.CODE_034)
        self.assertEqual(ev.status, RadianEvent.STATUS_UNKNOWN)
        self.assertEqual(ev.attempts.first().outcome, "unknown")

        contact = CommercialContact.objects.create(
            tenant=self.tenant,
            contact_type=CommercialContact.TYPE_SUPPLIER,
            company_name="PROV 052",
            dni="77777777",
        )
        sup = SupplierProfile.objects.create(
            company=self.company,
            contact=contact,
            invoicing_obligation=SupplierProfile.OBLIGATION_NOT_OBLIGATED,
            classification_confirmed=True,
        )
        ds = SupportDocument.objects.create(
            company=self.company,
            environment="sandbox",
            supplier=sup,
            operation_date=date(2026, 12, 15),
            status=SupportDocument.STATUS_VALIDATED,
            fiscal_number="DS10",
            cuds="cuds-ds-10",
            subtotal_amount=Decimal("100000.00"),
            tax_total=Decimal("19000.00"),
            total_fiscal=Decimal("119000.00"),
        )
        na = create_adjustment_note_draft(
            company=self.company,
            source_document_id=ds.id,
            data={
                "correction_type": SupportAdjustmentNote.CORRECTION_PARTIAL,
                "discrepancy_description": "Ajuste con IVA",
                "lines": [{"description": "Servicio", "quantity": 1, "unit_price": 50000, "tax_percent": 19}],
            },
            user=self.user,
        )
        na_payload = build_adjustment_note_payload(na)
        self.assertIn("tax_totals", na_payload)
        self.assertEqual(na_payload["tax_totals"][0]["tax_amount"], "9500.00")

        na.status = SupportDocument.STATUS_VERIFYING
        na.save(update_fields=["status"])
        with self.assertRaises(AdjustmentNoteError):
            emit_adjustment_note(na, user=self.user, simulate=True)

        with patch("apps.invoicing.pdf_renderer.render_html_to_pdf", return_value=b"%PDF-1.4\nvalid-pdf"):
            persist_support_response_files(ds, {})
        self.assertTrue(ds.files.filter(file_type="PDF").exists())
        self.assertGreater(len(build_support_zip_bytes(ds)), 50)

        call_command("diagnose_fiscal_integrity")

    def test_extract_matias_error_message_preserves_dian_rules_and_payment_means_catalog(self):
        from apps.dian.fiscal_engine import classify_matias_response, extract_matias_error_message
        from apps.dian.payment_means import normalize_payment_means_catalog, resolve_payment_mean_name

        resp = {
            "ok": True,
            "status_code": 200,
            "data": {
                "message": "Error genérico",
                "response": {
                    "IsValid": "false",
                    "StatusCode": "99",
                    "StatusMessage": "Validación contiene errores.",
                    "ErrorMessage": {
                        "string": [
                            "Regla: FAD15, Rechazo: COP no catálogo",
                            "Regla: FAJ43, Rechazo: emisor 13 no catálogo",
                            "Regla: FAD15, Rechazo: COP no catálogo",
                        ]
                    },
                },
            },
        }
        classification, code, extracted = classify_matias_response(resp)
        self.assertEqual(classification, "rejected")
        self.assertEqual(code, "99")
        msg = extract_matias_error_message(extracted, response=resp)
        self.assertIn("FAD15", msg)
        self.assertIn("FAJ43", msg)
        self.assertEqual(msg.count("FAD15"), 1)

        raw_means = [
            {"id": 47, "code": "47", "name": "47"},
            {"id": 10, "code": "10", "name": "Efectivo"},
            {"id": 10, "code": "10", "name": "Duplicado"},
            {"id": 42, "code": "42", "name": "Código 42"},
            {"id": 48, "code": "48", "name": ""},
            {"id": 49, "code": "49", "name": "Medio de pago 49"},
            {"id": 999, "code": "999", "name": "999"},
        ]
        normalized = normalize_payment_means_catalog(raw_means)
        ids = [item["id"] for item in normalized]
        self.assertEqual(ids, [10, 47, 49, 48, 42])
        names = {item["id"]: item["name"] for item in normalized}
        self.assertEqual(names[10], "Efectivo")
        self.assertEqual(names[47], "Transferencia débito bancaria")
        self.assertEqual(names[49], "Tarjeta débito")
        self.assertEqual(names[48], "Tarjeta de crédito")
        self.assertEqual(names[42], "Consignación bancaria")
        self.assertEqual(resolve_payment_mean_name(47, "47"), "Transferencia débito bancaria")
        self.assertEqual(resolve_payment_mean_name(20, "Código 20"), "Cheque")
