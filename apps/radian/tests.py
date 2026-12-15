from __future__ import annotations

import io
import zipfile
from datetime import datetime
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.companies.models import Company, CompanyProviderLink
from apps.dian.matias_service import encrypt_secret
from apps.dian.models import MatiasConnection
from apps.invoicing.models import ElectronicNote, FiscalReviewRequest, SalesInvoice
from apps.invoicing.notes import NoteError, save_note_draft
from apps.radian.models import (
    RadianCompanyConfig,
    RadianDocument,
    RadianEvent,
    RadianUsageRecord,
)
from apps.radian.services.configuration import (
    bootstrap_radian_for_company,
    get_or_create_radian_config,
    sync_reception_people,
)
from apps.radian.services.synchronization import sync_issued_credit_invoices
from apps.radian.services.deadlines import add_colombian_business_days
from apps.radian.services.documents import read_radian_file_bytes, store_radian_document_file
from apps.radian.services.event_rules import validate_event_preconditions
from apps.radian.services.events import send_bulk_ack_030, send_individual_event, send_tacit_acceptance_034
from apps.radian.services.imports import import_by_bulk_keys, import_by_excel, import_by_track_id
from apps.radian.services.matias_client import RadianIntegrationError, call_matias_radian
from apps.radian.services.recovery import diagnose_radian_document, escalate_to_fiscal_review
from apps.tenants.models import Tenant, TenantUser

User = get_user_model()


class RadianModuleTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="radian-qa@nuvvi.local",
            password="Password123!",
            first_name="QA",
            last_name="Radian",
        )
        self.tenant = Tenant.objects.create(
            name="Tenant Radian QA",
            status=Tenant.Status.ACTIVE,
        )
        TenantUser.objects.create(
            tenant=self.tenant,
            user=self.user,
            role=TenantUser.Role.OWNER,
            is_active=True,
        )
        self.company = Company.objects.create(
            tenant=self.tenant,
            owner_user=self.user,
            legal_name="EMPRESA RADIAN QA S.A.S.",
            trade_name="RADIAN QA",
            nit="900123456",
            verification_digit="7",
            email="contacto@radianqa.co",
            environment="sandbox",
        )
        self.other_company = Company.objects.create(
            tenant=self.tenant,
            owner_user=self.user,
            legal_name="OTRA EMPRESA S.A.S.",
            trade_name="OTRA",
            nit="800999888",
            verification_digit="1",
            email="otra@radianqa.co",
            environment="sandbox",
        )
        self.connection = MatiasConnection.objects.create(
            environment="sandbox",
            base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
            encrypted_access_token=encrypt_secret("pat-sandbox-test-token"),
        )
        CompanyProviderLink.objects.create(
            company=self.company,
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            environment="sandbox",
            matias_client_uuid="11111111-1111-4111-8111-111111111111",
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_config_defaults_to_manual_mode_and_isolates_companies(self):
        cfg = get_or_create_radian_config(self.company)
        other_cfg = get_or_create_radian_config(self.other_company)
        self.assertFalse(cfg.send_events_auto)
        self.assertNotEqual(cfg.id, other_cfg.id)

    @patch("apps.radian.services.matias_client.matias_request")
    def test_reception_not_in_plan_updates_status_without_suspending(self, mock_req):
        mock_req.return_value = {
            "ok": False,
            "status_code": 403,
            "data": {
                "success": False,
                "error_code": "RECEPTION_NOT_IN_PLAN",
                "message": "El plan FREE no incluye la recepción de facturas ni los eventos RADIAN.",
            },
        }
        with self.assertRaises(RadianIntegrationError) as ctx:
            call_matias_radian(self.company, "/events/reception-people", method="GET")
        self.assertEqual(ctx.exception.error_code, "RECEPTION_NOT_IN_PLAN")
        cfg = RadianCompanyConfig.objects.get(company=self.company, environment="sandbox")
        self.assertEqual(cfg.last_plan_status, "reception_not_in_plan")

    @patch("apps.radian.services.matias_client.matias_request")
    def test_sync_reception_people_upserts_default_person(self, mock_req):
        mock_req.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {
                "success": True,
                "dataRecord": {
                    "send_events": False,
                    "default_person_uuid": "9b1d2c3e-4f50-4a6b-8c7d-0e1f2a3b4c5d",
                    "people": [
                        {
                            "uuid": "9b1d2c3e-4f50-4a6b-8c7d-0e1f2a3b4c5d",
                            "identity_document_id": 1,
                            "dni": "1234567890",
                            "first_name": "Ana",
                            "last_name": "Pérez",
                            "email": "recepcion@radianqa.co",
                            "is_default": True,
                        }
                    ],
                },
            },
        }
        res = sync_reception_people(self.company)
        self.assertEqual(len(res["people"]), 1)
        self.assertEqual(res["config"].default_reception_person_uuid, "9b1d2c3e-4f50-4a6b-8c7d-0e1f2a3b4c5d")

    @patch("apps.radian.services.matias_client.matias_request")
    def test_imports_and_anti_idor_receiver_nit_check(self, mock_req):
        with self.assertRaises(RadianIntegrationError) as ctx:
            import_by_excel(
                self.company,
                user=self.user,
                file_bytes=b"fake-xlsx-bytes",
                expected_receiver_nit="999999999",
            )
        self.assertEqual(ctx.exception.error_code, "RECEIVER_NIT_MISMATCH")

        mock_req.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {"success": True, "id": 42, "message": "Documento encolado para procesamiento."},
        }
        res = import_by_track_id(self.company, user=self.user, track_id="a" * 96)
        self.assertEqual(res["document"].matias_reception_id, 42)

        mock_req.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {"success": True, "total_rows": 2, "queued": 2, "skipped": 0, "cash": 0},
        }
        bulk = import_by_bulk_keys(
            self.company,
            user=self.user,
            document_keys=["b" * 96, "c" * 96],
            expected_receiver_nit="900.123.456-7",
        )
        self.assertEqual(bulk["job"].queued_count, 2)

    @override_settings(DOCUMENTS_LOCAL_ROOT="/tmp/nuvvi_radian_test_docs")
    def test_document_storage_xxe_zip_security_and_sha256(self):
        doc = RadianDocument.objects.create(
            company=self.company,
            environment="sandbox",
            cufe_cude="d" * 96,
            folio="FE100",
        )
        with self.assertRaises(RadianIntegrationError) as ctx:
            store_radian_document_file(
                document=doc,
                file_type="XML",
                file_name="evil.xml",
                mime_type="application/xml",
                data=b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><Invoice/>',
            )
        self.assertEqual(ctx.exception.error_code, "UNSAFE_XML_XXE")

        bad_zip = io.BytesIO()
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("../../etc/passwd", "x")
        with self.assertRaises(RadianIntegrationError) as zctx:
            store_radian_document_file(
                document=doc,
                file_type="ZIP",
                file_name="bad.zip",
                mime_type="application/zip",
                data=bad_zip.getvalue(),
            )
        self.assertEqual(zctx.exception.error_code, "ZIP_PATH_TRAVERSAL")

        saved = store_radian_document_file(
            document=doc,
            file_type="XML",
            file_name="invoice.xml",
            mime_type="application/xml",
            data=b"<Invoice><ID>FE100</ID></Invoice>",
        )
        self.assertEqual(len(saved.sha256_hash), 64)
        self.assertEqual(read_radian_file_bytes(saved), b"<Invoice><ID>FE100</ID></Invoice>")

    def test_colombian_business_days_weekend_holiday_and_year_rollover(self):
        bogota = ZoneInfo("America/Bogota")
        # 30 de diciembre de 2026 es miércoles -> +1 = dic 31 (jueves), ene 1 es festivo, ene 2-3 fin de semana, +2 = ene 4 (lunes), +3 = ene 5 (martes)
        start = datetime(2026, 12, 30, 10, 0, 0, tzinfo=bogota)
        deadline_utc = add_colombian_business_days(start, 3)
        deadline_local = deadline_utc.astimezone(bogota)
        self.assertEqual(deadline_local.date().isoformat(), "2027-01-05")

    @patch("apps.radian.services.matias_client.matias_request")
    def test_event_lifecycle_030_032_033_cash_block_and_http200_rejection_usage(self, mock_req):
        cash_doc = RadianDocument.objects.create(
            company=self.company,
            environment="sandbox",
            cufe_cude="e" * 96,
            folio="CONTADO1",
            payment_form=RadianDocument.PAYMENT_CASH,
            is_credit_eligible=False,
        )
        ok, _ = validate_event_preconditions(cash_doc, RadianEvent.CODE_030)
        self.assertFalse(ok)

        doc = RadianDocument.objects.create(
            company=self.company,
            environment="sandbox",
            cufe_cude="f" * 96,
            folio="FE200",
            matias_reception_id=200,
            payment_form=RadianDocument.PAYMENT_CREDIT,
            is_credit_eligible=True,
        )

        # HTTP 200 pero DIAN IsValid="false" -> REJECTED y SIN consumo de RadianUsageRecord
        mock_req.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {
                "success": True,
                "data": {"IsValid": "false", "StatusCode": "99", "StatusMessage": "Rechazo DIAN simulado"},
            },
        }
        ev_rej = send_individual_event(self.company, doc, event_code=RadianEvent.CODE_030)
        self.assertEqual(ev_rej.status, RadianEvent.STATUS_REJECTED)
        self.assertEqual(RadianUsageRecord.objects.filter(company=self.company).count(), 0)

        # Reintento válido 030 -> ACCEPTED y 1 consumo
        mock_req.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {"success": True, "data": {"IsValid": "true", "StatusCode": "00"}},
        }
        ev_030 = send_individual_event(self.company, doc, event_code=RadianEvent.CODE_030)
        self.assertEqual(ev_030.status, RadianEvent.STATUS_ACCEPTED)
        self.assertEqual(RadianUsageRecord.objects.filter(company=self.company).count(), 1)

        # 032 y 033 en secuencia
        ev_032 = send_individual_event(self.company, doc, event_code=RadianEvent.CODE_032)
        self.assertEqual(ev_032.status, RadianEvent.STATUS_ACCEPTED)
        ev_033 = send_individual_event(self.company, doc, event_code=RadianEvent.CODE_033)
        self.assertEqual(ev_033.status, RadianEvent.STATUS_ACCEPTED)
        doc.refresh_from_db()
        self.assertEqual(doc.radian_state, RadianDocument.STATE_ACCEPTED_033)

    @patch("apps.radian.services.matias_client.matias_request")
    def test_tacit_acceptance_034_and_bulk_ack_030(self, mock_req):
        issued_doc = RadianDocument.objects.create(
            company=self.company,
            environment="sandbox",
            direction=RadianDocument.DIRECTION_ISSUED,
            cufe_cude="1" * 96,
            folio="FV500",
            payment_form=RadianDocument.PAYMENT_CREDIT,
            is_credit_eligible=True,
        )
        bogota = ZoneInfo("America/Bogota")
        old_032 = datetime(2026, 12, 1, 9, 0, 0, tzinfo=bogota)
        RadianEvent.objects.create(
            company=self.company,
            environment="sandbox",
            document=issued_doc,
            event_code=RadianEvent.CODE_030,
            status=RadianEvent.STATUS_ACCEPTED,
            event_at=old_032,
        )
        RadianEvent.objects.create(
            company=self.company,
            environment="sandbox",
            document=issued_doc,
            event_code=RadianEvent.CODE_032,
            status=RadianEvent.STATUS_ACCEPTED,
            event_at=old_032,
        )
        mock_req.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {"success": True, "event_number": "EV034-1", "cude": "cude034"},
        }
        ev_034 = send_tacit_acceptance_034(self.company, issued_doc)
        self.assertEqual(ev_034.status, RadianEvent.STATUS_ACCEPTED)
        issued_doc.refresh_from_db()
        self.assertEqual(issued_doc.radian_state, RadianDocument.STATE_TACIT_034)

        rec_doc = RadianDocument.objects.create(
            company=self.company,
            environment="sandbox",
            cufe_cude="2" * 96,
            folio="FE300",
            matias_reception_id=300,
        )
        mock_req.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {
                "success": True,
                "results": [{"document_id": 300, "event_id": 901, "document_status": "PROCESSING"}],
            },
        }
        bulk_res = send_bulk_ack_030(self.company, [rec_doc])
        self.assertEqual(bulk_res["results"][0]["document_status"], "PROCESSING")

    def test_smart_recovery_diagnostics_and_api_endpoints(self):
        doc = RadianDocument.objects.create(
            company=self.company,
            environment="sandbox",
            cufe_cude="3" * 96,
            folio="FE999",
            total_amount=Decimal("250000.00"),
            radian_state=RadianDocument.STATE_REQUIRES_ATTENTION,
        )
        RadianEvent.objects.create(
            company=self.company,
            environment="sandbox",
            document=doc,
            event_code=RadianEvent.CODE_030,
            status=RadianEvent.STATUS_UNKNOWN,
        )
        diag = diagnose_radian_document(doc)
        self.assertEqual(diag["status"], "missing_numbering")

        review = escalate_to_fiscal_review(doc, user=self.user)
        self.assertEqual(FiscalReviewRequest.objects.filter(id=review.id).count(), 1)
        self.assertTrue(review.reference.startswith("REV-RAD-"))
        # Deduplicado
        review_again = escalate_to_fiscal_review(doc, user=self.user)
        self.assertEqual(review.id, review_again.id)

        summary_resp = self.client.get("/api/radian/summary/", {"company_id": str(self.company.id)})
        self.assertEqual(summary_resp.status_code, 200)
        self.assertEqual(summary_resp.data["kpis"]["received_total"], 1)

        docs_resp = self.client.get("/api/radian/documents/", {"company_id": str(self.company.id)})
        self.assertEqual(docs_resp.status_code, 200)
        self.assertEqual(len(docs_resp.data["results"]), 1)

    @patch("apps.radian.services.matias_client.matias_request")
    def test_claim_031_lgc03_preserves_evidence_and_bootstrap_mode_check(self, mock_req):
        doc = RadianDocument.objects.create(
            company=self.company,
            environment="sandbox",
            cufe_cude="4" * 96,
            folio="FE401",
            payment_form=RadianDocument.PAYMENT_CREDIT,
            is_credit_eligible=True,
        )
        RadianEvent.objects.create(
            company=self.company,
            environment="sandbox",
            document=doc,
            event_code=RadianEvent.CODE_030,
            status=RadianEvent.STATUS_ACCEPTED,
        )
        mock_req.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {
                "success": True,
                "data": {"IsValid": "false", "StatusCode": "LGC03", "StatusMessage": "LGC03: requiere evento 032"},
            },
        }
        ev_031 = send_individual_event(self.company, doc, event_code=RadianEvent.CODE_031, claim_code="02")
        self.assertEqual(ev_031.status, RadianEvent.STATUS_REJECTED)
        self.assertTrue(
            FiscalReviewRequest.objects.filter(
                radian_document=doc, problem_code="radian_031_requires_032_lgc03"
            ).exists()
        )

        # Bootstrap detecta modo remoto automático
        mock_req.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {"success": True, "dataRecord": {"send_events": True, "people": []}},
        }
        boot = bootstrap_radian_for_company(self.company, sync_remote=True)
        self.assertTrue(boot["remote_mode_mismatch"])
        self.assertFalse(boot["ready_for_events"])

    def test_credit_note_full_cancellation_blocked_after_radian_033_and_issued_sync(self):
        from apps.invoicing.fiscal import FiscalError
        from apps.invoicing.notes_emission import start_note_emission

        inv = SalesInvoice.objects.create(
            company=self.company,
            environment="sandbox",
            status=SalesInvoice.STATUS_VALIDATED,
            payment_terms=SalesInvoice.PAYMENT_CREDIT,
            customer_name="COMPRADOR QA",
            customer_dni="900888777",
            fiscal_number="FEV500",
            cufe="5" * 96,
            subtotal_net=Decimal("100000.00"),
            tax_total=Decimal("19000.00"),
            total=Decimal("119000.00"),
        )
        # Nota histórica validada antes de aceptación RADIAN permanece intacta y consultable
        hist_note = save_note_draft(
            company=self.company,
            invoice=inv,
            data={
                "note_type": ElectronicNote.TYPE_CREDIT,
                "adjustment_kind": ElectronicNote.ADJUSTMENT_DISCOUNT,
                "lines": [{"description": "Descuento previo", "quantity": 1, "unit_price": 10000}],
            },
        )
        synced = sync_issued_credit_invoices(self.company)
        self.assertEqual(len(synced), 1)
        RadianEvent.objects.create(
            company=self.company,
            environment="sandbox",
            document=synced[0],
            event_code=RadianEvent.CODE_033,
            status=RadianEvent.STATUS_ACCEPTED,
        )
        # Todas las variantes asociadas (anulación, parcial/devolución, ajuste y nota débito) se bloquean
        for ntype, akind in (
            (ElectronicNote.TYPE_CREDIT, ElectronicNote.ADJUSTMENT_FULL_CANCELLATION),
            (ElectronicNote.TYPE_CREDIT, ElectronicNote.ADJUSTMENT_RETURN),
            (ElectronicNote.TYPE_CREDIT, ElectronicNote.ADJUSTMENT_PRICE_ADJUSTMENT),
            (ElectronicNote.TYPE_DEBIT, ElectronicNote.ADJUSTMENT_DEBIT_VALUE),
        ):
            with self.assertRaises(NoteError) as ctx:
                save_note_draft(
                    company=self.company,
                    invoice=inv,
                    data={
                        "note_type": ntype,
                        "adjustment_kind": akind,
                        "lines": [{"description": "Item", "quantity": 1, "unit_price": 10000}],
                    },
                )
            self.assertEqual(ctx.exception.code, "radian_accepted_note_blocked")

        # La emisión efectiva de una nota borrador previa también se bloquea al detectar 033/034
        with self.assertRaises(FiscalError) as fctx:
            start_note_emission(hist_note, actor=self.user, simulate=True)
        self.assertEqual(fctx.exception.code, "radian_accepted_note_blocked")
