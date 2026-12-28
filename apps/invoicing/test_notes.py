from __future__ import annotations

from decimal import Decimal
import io
import shutil
import tempfile
import zipfile
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.billing.models import SubscriptionModuleBalance
from apps.companies.models import CompanyProviderLink
from apps.plans.models import Plan
from apps.subscriptions.models import Subscription
from apps.inventory.models import StockBalance, StockMovement
from apps.invoicing.email_templates import build_note_email_content, build_note_email_subject
from apps.invoicing.models import (
    ElectronicNote,
    InvoiceDocument,
    SalesInvoice,
    SalesInvoiceLine,
    SalesInvoiceLineTax,
)
from apps.invoicing.notes import invoice_adjustment_summary
from apps.invoicing.notes_documents import build_note_dian_zip, dian_note_filename, store_note_document
from apps.invoicing.pdf_templates import build_note_pdf_html
from apps.invoicing.test_emission import configure_connection, make_catalog, make_company
from apps.tenants.models import TenantUser


class ElectronicNotesTests(TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.override = override_settings(DOCUMENTS_LOCAL_ROOT=self.tmpdir)
        self.override.enable()
        configure_connection()
        self.user = User.objects.create_user(email="notes@nuvvi.local", password="x", full_name="Notes")
        self.company = make_company(name="Notas", owner=self.user)
        TenantUser.objects.create(tenant=self.company.tenant, user=self.user, role=TenantUser.Role.OWNER)
        CompanyProviderLink.objects.create(
            company=self.company,
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            environment="sandbox",
            matias_client_uuid="client-notes",
        )
        self.catalog = make_catalog(self.company)
        now = timezone.now()
        plan = Plan.objects.create(code="plan-notas-test", name="Plan Notas")
        sub = Subscription.objects.create(
            tenant=self.company.tenant,
            plan=plan,
            status=Subscription.Status.ACTIVE,
            current_period_start=now - timezone.timedelta(days=1),
            current_period_end=now + timezone.timedelta(days=29),
        )
        SubscriptionModuleBalance.objects.create(
            tenant=self.company.tenant,
            subscription=sub,
            company=self.company,
            module=SubscriptionModuleBalance.Module.INVOICING,
            status=SubscriptionModuleBalance.Status.ACTIVE,
            quota=50,
            committed_documents=0,
            consumed_documents=0,
            period_starts_at=now - timezone.timedelta(days=1),
            period_ends_at=now + timezone.timedelta(days=29),
        )
        self.other_user = User.objects.create_user(email="other_notes@nuvvi.local", password="x", full_name="Other")
        self.other_company = make_company(name="Other Notas", owner=self.other_user)
        TenantUser.objects.create(tenant=self.other_company.tenant, user=self.other_user, role=TenantUser.Role.OWNER)

        self.invoice = SalesInvoice.objects.create(
            company=self.company,
            environment="sandbox",
            status=SalesInvoice.STATUS_VALIDATED,
            fiscal_number="FEV10",
            prefix="FEV",
            number=10,
            cufe="cufe-original-fev10-123456",
            customer_name="Cliente Pruebas",
            customer_dni="1006116883",
            customer_snapshot={"email": "cliente@example.com", "identity_document_code": "13"},
            location=self.catalog["location"],
            warehouse=self.catalog["warehouse"],
            subtotal_gross=Decimal("500000.00"),
            subtotal_net=Decimal("500000.00"),
            tax_total=Decimal("95000.00"),
            total=Decimal("595000.00"),
            issued_at=timezone.now(),
            validated_at=timezone.now(),
        )
        self.inv_line = SalesInvoiceLine.objects.create(
            invoice=self.invoice,
            position=0,
            variant=self.catalog["variant"],
            product=self.catalog["product"],
            product_name=self.catalog["product"].name,
            variant_sku=self.catalog["variant"].sku,
            description=self.catalog["product"].name,
            unit_code="70",
            unit_name="Unidad",
            quantity=Decimal("10.000"),
            unit_price=Decimal("50000.0000"),
            net_unit_price=Decimal("50000.0000"),
            gross_amount=Decimal("500000.00"),
            net_amount=Decimal("500000.00"),
            tax_amount=Decimal("95000.00"),
            total=Decimal("595000.00"),
        )
        SalesInvoiceLineTax.objects.create(
            line=self.inv_line,
            tax_id="1",
            code="01",
            name="IVA 19%",
            kind="percent",
            rate=Decimal("19.0000"),
            taxable_base=Decimal("500000.00"),
            amount=Decimal("95000.00"),
        )

        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _headers(self):
        return {"HTTP_X_COMPANY_ID": str(self.company.pk)}

    def test_partial_credit_note_tracks_balances_and_blocks_overcredit(self):
        loc = self.catalog["location"]
        variant = self.catalog["variant"]
        before_qty = StockBalance.objects.get(company=self.company, variant=variant, location=loc).quantity

        res = self.client.post(
            "/api/invoicing/notes/",
            {
                "source_invoice_id": str(self.invoice.pk),
                "note_type": "credit",
                "adjustment_kind": "return",
                "correction_code": "1",
                "physical_return": True,
                "location_id": loc.pk,
                "lines": [{"source_line_id": str(self.inv_line.pk), "quantity": "3"}],
            },
            format="json",
            **self._headers(),
        )
        self.assertEqual(res.status_code, 201)
        note_id = res.data["id"]
        self.assertEqual(Decimal(res.data["total"]), Decimal("178500.00"))

        with override_settings(CELERY_EAGER=True):
            issue = self.client.post(f"/api/invoicing/notes/{note_id}/issue/", {"simulate": True}, format="json", **self._headers())
        self.assertEqual(issue.status_code, 202)
        note = ElectronicNote.objects.get(pk=note_id)
        self.assertEqual(note.status, ElectronicNote.STATUS_VALIDATED)
        self.assertEqual(note.inventory_state, ElectronicNote.INVENTORY_CONFIRMED)

        after_qty = StockBalance.objects.get(company=self.company, variant=variant, location=loc).quantity
        self.assertEqual(after_qty, before_qty + Decimal("3.000"))

        summary = invoice_adjustment_summary(self.invoice)
        self.assertEqual(Decimal(summary["lines"][0]["available_quantity"]), Decimal("7.000"))
        self.assertEqual(Decimal(summary["available_credit_amount"]), Decimal("416500.00"))
        self.assertFalse(summary["can_full_cancel"])

        over = self.client.post(
            "/api/invoicing/notes/",
            {
                "source_invoice_id": str(self.invoice.pk),
                "note_type": "credit",
                "adjustment_kind": "return",
                "correction_code": "1",
                "physical_return": True,
                "location_id": loc.pk,
                "lines": [{"source_line_id": str(self.inv_line.pk), "quantity": "8"}],
            },
            format="json",
            **self._headers(),
        )
        self.assertEqual(over.status_code, 400)

    def test_price_discount_and_debit_note_do_not_move_inventory(self):
        before_movs = StockMovement.objects.filter(company=self.company).count()
        with override_settings(CELERY_EAGER=True):
            res = self.client.post(
                "/api/invoicing/notes/",
                {
                    "source_invoice_id": str(self.invoice.pk),
                    "note_type": "debit",
                    "adjustment_kind": "debit_value",
                    "correction_code": "3",
                    "lines": [
                        {
                            "product_name": "Ajuste por diferencia de precio",
                            "quantity": "1",
                            "unit_price": "100000",
                            "taxes": [{"tax_id": "1", "code": "01", "name": "IVA 19%", "kind": "percent", "rate": "19"}],
                        }
                    ],
                },
                format="json",
                **self._headers(),
            )
            self.assertEqual(res.status_code, 201)
            self.client.post(f"/api/invoicing/notes/{res.data['id']}/issue/", {"simulate": True}, format="json", **self._headers())

        after_movs = StockMovement.objects.filter(company=self.company).count()
        self.assertEqual(before_movs, after_movs)
        summary = invoice_adjustment_summary(self.invoice)
        self.assertEqual(summary["commercial_status"], "with_debit_charges")
        self.assertEqual(Decimal(summary["commercial_adjusted_total"]), Decimal("714000.00"))

    @patch("apps.invoicing.notes_emission.resolve_note_resolution", return_value={"resolution_number": "18760000001", "prefix": "NCFE"})
    @patch("apps.invoicing.notes_emission.matias_request", autospec=True)
    @patch("apps.invoicing.notes_emission.decrypt_secret", return_value="plain-token")
    def test_matias_autoincrement_credit_note_and_dian_documents(self, _dec, raw_mock, _res_mock):
        raw_mock.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {
                "uuid": "matias-nc-uuid-1",
                "XmlDocumentKey": "cude-nc-9999",
                "response": {
                    "IsValid": "true",
                    "StatusCode": "00",
                    "StatusDescription": "Procesado Correctamente.",
                    "StatusMessage": "La Nota Crédito NC1, ha sido autorizada.",
                    "XmlDocumentKey": "cude-nc-9999",
                },
            },
        }
        res = self.client.post(
            "/api/invoicing/notes/",
            {
                "source_invoice_id": str(self.invoice.pk),
                "note_type": "credit",
                "adjustment_kind": "full_cancellation",
                "correction_code": "2",
                "physical_return": False,
                "lines": [{"source_line_id": str(self.inv_line.pk), "quantity": "10"}],
            },
            format="json",
            **self._headers(),
        )
        self.assertEqual(res.status_code, 201)
        note_id = res.data["id"]

        with override_settings(MATIAS_INVOICE_EMISSION_ENABLED=True, MATIAS_SANDBOX_EMISSION_ENABLED=True, CELERY_EAGER=True, NUVVI_PDF_ENGINE_ENABLED=False):
            issue = self.client.post(f"/api/invoicing/notes/{note_id}/issue/", {}, format="json", **self._headers())
        self.assertEqual(issue.status_code, 202)
        self.assertTrue(raw_mock.called)
        self.assertTrue(raw_mock.call_args.args[1].startswith("/auto-increment/credit-notes"))
        payload = raw_mock.call_args.kwargs["payload"]
        self.assertEqual(payload["resolution_number"], "18760000001")
        self.assertEqual(payload["prefix"], "NCFE")
        self.assertEqual(payload["type_document_id"], 5)
        self.assertEqual(payload["operation_type_id"], 12)
        self.assertEqual(payload["send_email"], 0)
        self.assertEqual(payload["graphic_representation"], 0)
        self.assertEqual(payload["billing_reference"]["uuid"], "cufe-original-fev10-123456")

        note = ElectronicNote.objects.get(pk=note_id)
        self.assertEqual(note.status, ElectronicNote.STATUS_VALIDATED)
        self.assertEqual(note.cude, "cude-nc-9999")

        html = build_note_pdf_html(note)
        self.assertIn("Nota Crédito Electrónica", html)
        self.assertIn("cufe-original-fev10-123456", html)
        self.assertIn("cude-nc-9999", html)
        self.assertIn("Maria Paula Ramirez Ortegon", html)

        subject = build_note_email_subject(note)
        self.assertIn(";91;NUVVI", subject)
        email_html, _ = build_note_email_content(note, attachment_names=("z09005556660002600000001.zip",))
        self.assertIn("cude-nc-9999", email_html)

        att_buf = io.BytesIO()
        with zipfile.ZipFile(att_buf, "w") as zf:
            zf.writestr("ad09005556660002600000001.xml", b"<AttachedDocument/>")
        store_note_document(note, InvoiceDocument.TYPE_PDF, b"%PDF-1.4 note", mime_type="application/pdf")
        store_note_document(note, InvoiceDocument.TYPE_ATTACHED_DOCUMENT, att_buf.getvalue(), mime_type="application/zip")
        zip_doc = build_note_dian_zip(note)
        self.assertIsNotNone(zip_doc)
        self.assertEqual(zip_doc.name, dian_note_filename(note, InvoiceDocument.TYPE_ZIP))
        self.assertTrue(zip_doc.name.startswith("z"))

    def test_cross_tenant_note_access_is_blocked(self):
        self.client.force_authenticate(self.other_user)
        res = self.client.get("/api/invoicing/notes/", HTTP_X_COMPANY_ID=str(self.company.pk))
        self.assertEqual(res.status_code, 403)

    def test_debit_note_rejects_iva_when_issuer_not_iva_responsible(self):
        from apps.invoicing.models import ElectronicNote
        from apps.invoicing.notes import NoteError, save_note_draft

        self.company.accounting_regime_code = "49"
        self.company.accounting_regime_name = "No responsable de IVA"
        self.company.save(update_fields=["accounting_regime_code", "accounting_regime_name"])

        with self.assertRaises(NoteError) as ctx:
            save_note_draft(
                company=self.company,
                invoice=self.invoice,
                actor=self.user,
                data={
                    "note_type": ElectronicNote.TYPE_DEBIT,
                    "correction_code": "3",
                    "adjustment_mode": "debit_value",
                    "lines": [
                        {
                            "product_name": "Cargo adicional",
                            "quantity": "1",
                            "unit_price": "2000",
                            "price_includes_tax": False,
                            "taxes": [{"tax_id": "1", "code": "01", "name": "IVA 19%", "kind": "percent", "rate": "19"}],
                        }
                    ],
                },
            )
        self.assertEqual(ctx.exception.code, "incompatible_tax_for_issuer")

        # 0% / excluded tax line must succeed cleanly with exact total $2.000
        note = save_note_draft(
            company=self.company,
            invoice=self.invoice,
            actor=self.user,
            data={
                "note_type": ElectronicNote.TYPE_DEBIT,
                "correction_code": "3",
                "adjustment_mode": "debit_value",
                "lines": [
                    {
                        "product_name": "Cargo adicional",
                        "quantity": "1",
                        "unit_price": "2000",
                        "price_includes_tax": False,
                        "taxes": [],
                    }
                ],
            },
        )
        self.assertEqual(str(note.total), "2000.00")
