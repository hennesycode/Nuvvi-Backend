from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.companies.models import Company, CompanyProviderLink
from apps.contacts.models import CommercialContact
from apps.dian.matias_service import encrypt_secret
from apps.dian.models import MatiasConnection
from apps.invoicing.models import FiscalReviewRequest
from apps.suppliers.models import SupplierProfile
from apps.suppliers.serializers import SupplierWriteSerializer
from apps.support_documents.models import SupportAdjustmentNote, SupportDocument
from apps.support_documents.services.adjustment_notes import (
    AdjustmentNoteError,
    create_adjustment_note_draft,
    emit_adjustment_note,
)
from apps.support_documents.services.calculations import SupportCalculationError, compute_support_document_totals
from apps.support_documents.services.drafts import (
    SupportDraftError,
    clone_support_document,
    delete_support_document_draft,
    save_support_document_draft,
)
from apps.support_documents.services.emission import emit_support_document
from apps.support_documents.services.payloads import build_adjustment_note_payload, build_support_document_payload
from apps.support_documents.services.recovery import escalate_support_document_review
from apps.support_documents.services.weekly_accumulation import (
    group_operations_into_support_document,
    last_colombian_business_day_of_week,
    register_weekly_operation,
)
from apps.tenants.models import Tenant, TenantUser

User = get_user_model()


@override_settings(DOCUMENTS_LOCAL_ROOT="/tmp/nuvvi_ds_test_docs")
class SupportDocumentsModuleTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="ds-qa@nuvvi.local",
            password="Password123!",
            first_name="QA",
            last_name="Soporte",
        )
        self.tenant = Tenant.objects.create(name="Tenant DS QA", status=Tenant.Status.ACTIVE)
        TenantUser.objects.create(tenant=self.tenant, user=self.user, role=TenantUser.Role.OWNER, is_active=True)
        self.company = Company.objects.create(
            tenant=self.tenant,
            owner_user=self.user,
            legal_name="EMPRESA DS QA S.A.S.",
            trade_name="DS QA",
            nit="900123456",
            verification_digit="7",
            email="compras@dsqa.co",
            environment="sandbox",
        )
        MatiasConnection.objects.create(
            environment="sandbox",
            base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
            encrypted_access_token=encrypt_secret("pat-sandbox-ds"),
        )
        CompanyProviderLink.objects.create(
            company=self.company,
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            environment="sandbox",
            matias_client_uuid="22222222-2222-4222-8222-222222222222",
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _create_supplier(self, *, dni="1063279307", residence="resident", obligation="not_obligated"):
        payload = {
            "dni": dni,
            "company_name": "PROVEEDOR QA" if residence == "resident" else "FOREIGN VENDOR LLC",
            "tax_residence": residence,
            "invoicing_obligation": obligation,
            "email": f"prov-{dni}@test.co",
            "country_id": "45" if residence == "resident" else "239",
            "country_name": "Colombia" if residence == "resident" else "Estados Unidos",
            "city_id": "149" if residence == "resident" else "",
            "city_name": "Bogotá" if residence == "resident" else "VIRGINIA",
            "address": "Calle 1 # 2-3" if residence == "resident" else "NORTE DE VIRGINIA H10",
            "postal_code": "110111",
            "classification_confirmed": True,
        }
        ser = SupplierWriteSerializer(data=payload)
        self.assertTrue(ser.is_valid(), ser.errors)
        return ser.save_for_company(company=self.company, user=self.user)

    def test_supplier_reuses_existing_customer_contact_and_blocks_obligated(self):
        CommercialContact.objects.create(
            tenant=self.tenant,
            contact_type=CommercialContact.TYPE_CUSTOMER,
            identity_document_id="3",
            dni="777888999",
            company_name="TERCERO MIXTO",
            email="mixto@test.co",
        )
        sup = self._create_supplier(dni="777888999", obligation="obligated")
        sup.contact.refresh_from_db()
        self.assertEqual(sup.contact.contact_type, CommercialContact.TYPE_BOTH)
        self.assertEqual(CommercialContact.objects.filter(tenant=self.tenant, dni="777888999").count(), 1)

        with self.assertRaises(SupportDraftError) as ctx:
            save_support_document_draft(
                company=self.company,
                data={
                    "supplier_id": str(sup.id),
                    "lines": [{"description": "Servicio", "quantity": 1, "unit_price": 100000}],
                },
            )
        self.assertEqual(ctx.exception.code, "supplier_obligated_to_invoice")

    def test_calculations_block_reteica_and_keep_payable_amount_fiscal(self):
        with self.assertRaises(SupportCalculationError):
            compute_support_document_totals(
                [{"description": "Item", "quantity": 1, "unit_price": 100000, "retentions": [{"tax_id": "7", "percent": 1}]}]
            )

        res = compute_support_document_totals(
            [
                {
                    "description": "Consultoría",
                    "quantity": 1,
                    "unit_price": 100000,
                    "tax_percent": 19,
                    "retentions": [{"tax_id": "6", "percent": 10}],
                }
            ]
        )
        self.assertEqual(res["total_fiscal"], Decimal("119000.00"))
        self.assertEqual(res["retention_total"], Decimal("10000.00"))
        self.assertEqual(res["net_commercial_total"], Decimal("109000.00"))

    def test_payloads_resident_and_non_resident_contracts(self):
        res_sup = self._create_supplier(dni="10101010", residence="resident")
        non_sup = self._create_supplier(dni="444444055", residence="non_resident")

        doc_res = save_support_document_draft(
            company=self.company,
            data={
                "supplier_id": str(res_sup.id),
                "operation_date": "2026-12-15",
                "lines": [{"description": "Mantenimiento", "quantity": 1, "unit_price": 50000}],
            },
        )
        p_res = build_support_document_payload(doc_res)
        self.assertEqual(p_res["type_document_id"], 11)
        self.assertEqual(p_res["operation_type_id"], 9)
        self.assertNotIn("document_number", p_res)
        self.assertEqual(p_res["lines"][0]["invoice_period"]["start_date"], "2026-12-15")

        doc_non = save_support_document_draft(
            company=self.company,
            data={
                "supplier_id": str(non_sup.id),
                "operation_date": "2026-12-15",
                "lines": [{"description": "Cloud SaaS", "quantity": 1, "unit_price": 200000}],
            },
        )
        p_non = build_support_document_payload(doc_non)
        self.assertEqual(p_non["operation_type_id"], 10)
        self.assertNotIn("city_id", p_non["customer"])
        self.assertEqual(p_non["customer"]["city_name"], "VIRGINIA")

    @patch("apps.support_documents.services.emission.emission_enabled_for", return_value=True)
    @patch("apps.support_documents.services.emission.call_matias_radian")
    def test_emission_clone_patch_retry_and_adjustment_note(self, mock_call, _mock_enabled):
        from apps.support_documents.models import SupportDocumentConfig

        SupportDocumentConfig.objects.update_or_create(
            company=self.company,
            environment="sandbox",
            defaults={
                "ds_resolution_number": "18760001101",
                "ds_prefix": "DS",
                "ds_active": True,
                "na_resolution_number": "18760001501",
                "na_prefix": "NAS",
                "na_active": True,
            },
        )
        sup = self._create_supplier(dni="20202020", residence="resident")
        doc = save_support_document_draft(
            company=self.company,
            data={
                "supplier_id": str(sup.id),
                "operation_date": "2026-12-15",
                "lines": [{"description": "Servicio técnico", "quantity": 1, "unit_price": 150000}],
            },
        )
        cloned = clone_support_document(doc, user=self.user)
        self.assertEqual(cloned.status, SupportDocument.STATUS_DRAFT)
        self.assertEqual(cloned.cuds, "")
        delete_support_document_draft(cloned)

        # HTTP 200 con IsValid="false" -> REJECTED
        mock_call.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {
                "uuid": "remote-ds-uuid-1",
                "response": {"IsValid": "false", "StatusCode": "99", "ErrorMessage": {"string": ["Error DIAN"]}},
            },
        }
        emit_support_document(doc, user=self.user)
        doc.refresh_from_db()
        self.assertEqual(doc.status, SupportDocument.STATUS_REJECTED)

        # Reintento PATCH exitoso
        mock_call.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {
                "uuid": "remote-ds-uuid-1",
                "number": 12,
                "XmlDocumentKey": "cuds-valid-123456",
                "response": {"IsValid": "true", "StatusCode": "00", "StatusMessage": "Autorizado"},
            },
        }
        emit_support_document(doc, user=self.user)
        self.assertEqual(mock_call.call_args.kwargs["method"], "PATCH")
        doc.refresh_from_db()
        self.assertEqual(doc.status, SupportDocument.STATUS_VALIDATED)
        self.assertEqual(doc.cuds, "cuds-valid-123456")
        self.assertTrue(doc.files.exists())

        # Nota de Ajuste (simulada) anula comercialmente
        na = create_adjustment_note_draft(
            company=self.company,
            source_document_id=doc.id,
            data={
                "correction_type": SupportAdjustmentNote.CORRECTION_FULL_CANCELLATION,
                "discrepancy_response_id": "11",
                "discrepancy_description": "Anulación por error",
            },
            user=self.user,
        )
        na_payload = build_adjustment_note_payload(na)
        self.assertEqual(na_payload["type_document_id"], 15)
        self.assertEqual(na_payload["operation_type_id"], 1)
        self.assertEqual(na_payload["billing_reference"]["scheme_name"], "CUDS-SHA384")

        emit_adjustment_note(na, user=self.user, simulate=True)
        doc.refresh_from_db()
        self.assertEqual(doc.commercial_status, SupportDocument.COMMERCIAL_CANCELLED)

        with self.assertRaises(AdjustmentNoteError):
            create_adjustment_note_draft(
                company=self.company,
                source_document_id=doc.id,
                data={"discrepancy_description": "Segunda anulación"},
            )

    def test_weekly_accumulation_holidays_and_smart_resolution(self):
        # Semana de Navidad 2026: dic 25 es festivo viernes -> último día hábil = dic 24 (jueves)
        self.assertEqual(last_colombian_business_day_of_week(date(2026, 12, 22)), date(2026, 12, 24))

        sup = self._create_supplier(dni="30303030", residence="resident")
        op1 = register_weekly_operation(
            company=self.company,
            data={"supplier_id": str(sup.id), "operation_date": "2026-12-14", "description": "Día 1", "unit_price": 40000},
        )
        op2 = register_weekly_operation(
            company=self.company,
            data={"supplier_id": str(sup.id), "operation_date": "2026-12-15", "description": "Día 2", "unit_price": 60000},
        )
        grouped = group_operations_into_support_document(
            company=self.company,
            supplier_id=sup.id,
            fiscal_week=op1.fiscal_week,
            user=self.user,
        )
        self.assertEqual(grouped.generation_mode, SupportDocument.MODE_WEEKLY)
        self.assertEqual(grouped.total_fiscal, Decimal("100000.00"))
        self.assertEqual(grouped.lines.first().description_code, "2")

        rev = escalate_support_document_review(grouped, user=self.user)
        self.assertTrue(rev.reference.startswith("REV-DS-"))
        self.assertEqual(FiscalReviewRequest.objects.filter(id=rev.id).count(), 1)

    def test_foreign_currency_exchange_rate_rules_and_non_resident_adjustment_note(self):
        non_sup = self._create_supplier(dni="555555055", residence="non_resident")
        doc_fx = save_support_document_draft(
            company=self.company,
            data={
                "supplier_id": str(non_sup.id),
                "operation_date": "2026-12-15",
                "currency": "USD",
                "exchange_rate": "4125.50",
                "lines": [{"description": "Cloud API USD", "quantity": 1, "unit_price": 100}],
            },
        )
        p_fx = build_support_document_payload(doc_fx)
        # Regla FAD15a: currency_id raíz permanece en 272 (COP) aunque el proveedor sea extranjero/USD
        self.assertEqual(p_fx["currency_id"], 272)
        # Regla FAR03: base_rate == exchange_rate y exchange_rate != 1.00
        self.assertIn("payment_exchange_rate", p_fx)
        self.assertEqual(p_fx["payment_exchange_rate"]["exchange_rate"], 4125.5)
        self.assertEqual(p_fx["payment_exchange_rate"]["base_rate"], 4125.5)

        doc_fx.status = SupportDocument.STATUS_VALIDATED
        doc_fx.cuds = "cuds-fx-999"
        doc_fx.fiscal_number = "DS100"
        doc_fx.document_number = "100"
        doc_fx.save(update_fields=["status", "cuds", "fiscal_number", "document_number"])

        na_fx = create_adjustment_note_draft(
            company=self.company,
            source_document_id=doc_fx.id,
            data={
                "correction_type": SupportAdjustmentNote.CORRECTION_PARTIAL,
                "discrepancy_response_id": "13",
                "discrepancy_description": "Ajuste USD",
                "lines": [{"description": "Cloud API USD", "quantity": 1, "unit_price": 50}],
            },
            user=self.user,
        )
        na_fx_payload = build_adjustment_note_payload(na_fx)
        self.assertEqual(na_fx_payload["operation_type_id"], 10)
        self.assertEqual(na_fx_payload["currency_id"], 272)
        self.assertEqual(na_fx_payload["payment_exchange_rate"]["base_rate"], 4125.5)

    def test_contingency_deadline_48h_and_zip_email_delivery(self):
        from datetime import datetime, timezone as dt_timezone
        from apps.support_documents.services.documents import build_support_zip_bytes, send_support_document_email
        from apps.support_documents.services.recovery import compute_ds_contingency_deadline, diagnose_support_document

        # Res. 227/2025: restablecimiento 2026-12-15 14:30 Bogota -> día siguiente 00:00 + 48h = 2026-12-18 00:00 Bogota (05:00 UTC)
        restored_utc = datetime(2026, 12, 15, 19, 30, tzinfo=dt_timezone.utc)
        deadline = compute_ds_contingency_deadline(restored_utc)
        self.assertEqual(deadline, datetime(2026, 12, 18, 5, 0, tzinfo=dt_timezone.utc))

        sup = self._create_supplier(dni="60606060", residence="resident")
        doc = save_support_document_draft(
            company=self.company,
            data={
                "supplier_id": str(sup.id),
                "operation_date": "2026-12-15",
                "lines": [{"description": "Soporte", "quantity": 1, "unit_price": 80000}],
            },
        )
        doc.status = SupportDocument.STATUS_VERIFYING
        doc.save(update_fields=["status"])
        diag = diagnose_support_document(doc)
        self.assertIn("contingency_deadline_at", diag)

        doc.status = SupportDocument.STATUS_VALIDATED
        doc.fiscal_number = "DS77"
        doc.cuds = "cuds-zip-77"
        doc.save(update_fields=["status", "fiscal_number", "cuds"])

        from apps.support_documents.services.documents import persist_support_response_files
        persist_support_response_files(doc, {})

        zip_bytes = build_support_zip_bytes(doc)
        self.assertGreater(len(zip_bytes), 50)

        from unittest.mock import MagicMock

        fake_provider = MagicMock()
        fake_provider.send.return_value = "brevo-msg-001"
        with patch("apps.invoicing.email_providers.get_email_provider", return_value=fake_provider):
            res = send_support_document_email(doc, recipient_email="proveedor@example.com")
        self.assertTrue(res["sent"])
        self.assertEqual(res["provider_result"], "brevo-msg-001")
        sent_payload = fake_provider.send.call_args.args[0]
        self.assertEqual(sent_payload.to, ["proveedor@example.com"])
        self.assertEqual(sent_payload.attachments[0].filename, "DS_DS77.zip")

    def test_ds_assigns_unique_sequential_folio_when_matias_omits_or_repeats_number(self):
        from apps.support_documents.services.emission import assign_unique_ds_number

        sup = self._create_supplier(dni="70707070", residence="resident")
        d1 = save_support_document_draft(
            company=self.company,
            data={
                "supplier_id": str(sup.id),
                "operation_date": "2026-12-15",
                "lines": [{"description": "Servicio 1", "quantity": 1, "unit_price": 20000}],
            },
        )
        assign_unique_ds_number(SupportDocument, d1, {}, "DS")
        d1.status = SupportDocument.STATUS_VALIDATED
        d1.save()
        self.assertEqual(d1.fiscal_number, "DS1")

        d2 = save_support_document_draft(
            company=self.company,
            data={
                "supplier_id": str(sup.id),
                "operation_date": "2026-12-15",
                "lines": [{"description": "Servicio 2", "quantity": 1, "unit_price": 15000}],
            },
        )
        assign_unique_ds_number(SupportDocument, d2, {"number": 1}, "DS")
        self.assertEqual(d2.fiscal_number, "DS2")
        self.assertEqual(d2.document_number, "2")

    @patch("apps.support_documents.services.emission.emission_enabled_for", return_value=True)
    @patch("apps.support_documents.services.adjustment_notes.emission_enabled_for", return_value=True)
    def test_ds_and_nas_resolution_validation_isolation_and_no_cross_fallback(self, _mock_na_en, _mock_ds_en):
        from datetime import timedelta
        from django.utils import timezone
        from apps.billing.models import SubscriptionModuleBalance
        from apps.plans.models import Plan
        from apps.subscriptions.models import Subscription
        from apps.support_documents.models import SupportDocumentConfig
        from apps.support_documents.services.configuration import (
            DS_TYPE_DOCUMENT_ID,
            NA_TYPE_DOCUMENT_ID,
            resolve_active_ds_resolution,
            sync_ds_software_and_resolutions,
        )
        from apps.support_documents.services.emission import SupportEmissionError

        now = timezone.now()
        plan = Plan.objects.create(code="QA-DS-RES", name="Plan QA DS")
        sub = Subscription.objects.create(
            tenant=self.tenant,
            plan=plan,
            status=Subscription.Status.ACTIVE,
            current_period_start=now - timedelta(days=1),
            current_period_end=now + timedelta(days=30),
        )
        balance = SubscriptionModuleBalance.objects.create(
            subscription=sub,
            tenant=self.tenant,
            company=self.company,
            company_nit_snapshot=self.company.nit,
            module=SubscriptionModuleBalance.Module.INVOICING,
            quota=10,
            consumed_documents=0,
            committed_documents=0,
            period_starts_at=now - timedelta(days=1),
            period_ends_at=now + timedelta(days=30),
            status=SubscriptionModuleBalance.Status.ACTIVE,
        )

        # Otra empresa/ambiente con resolución activa NO debe filtrarse
        other_tenant = Tenant.objects.create(name="Other DS Tenant", status=Tenant.Status.ACTIVE)
        other_company = Company.objects.create(
            tenant=other_tenant,
            owner_user=self.user,
            legal_name="OTRA DS SAS",
            nit="900555666",
            email="otra@ds.local",
            environment="sandbox",
        )
        SupportDocumentConfig.objects.create(
            company=other_company,
            environment="sandbox",
            ds_resolution_number="18769991101",
            ds_prefix="DS",
            ds_active=True,
        )

        sup = self._create_supplier(dni="80808080", residence="resident")
        doc = save_support_document_draft(
            company=self.company,
            data={
                "supplier_id": str(sup.id),
                "operation_date": "2026-12-15",
                "lines": [{"description": "Consultoría", "quantity": 1, "unit_price": 50000}],
            },
        )

        # 1) Sin resolución DS (11) -> 409 ds_resolution_missing antes de reservar cupo o transmitir
        with patch("apps.support_documents.services.configuration.sync_ds_software_and_resolutions", side_effect=RuntimeError("offline")):
            with self.assertRaises(SupportEmissionError) as ctx:
                emit_support_document(doc, user=self.user)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.code, "ds_resolution_missing")
        balance.refresh_from_db()
        self.assertEqual(balance.committed_documents, 0)
        self.assertEqual(balance.consumed_documents, 0)

        # 2) Resolución vencida -> ignorada y desactivada al sincronizar
        SupportDocumentConfig.objects.update_or_create(
            company=self.company,
            environment="sandbox",
            defaults={
                "ds_resolution_number": "18760000001",
                "ds_prefix": "DS",
                "ds_active": True,
                "ds_date_up": now.date() - timedelta(days=5),
            },
        )
        res_expired = resolve_active_ds_resolution(self.company, DS_TYPE_DOCUMENT_ID, allow_remote=False)
        self.assertEqual(res_expired["source"], "missing")

        with patch(
            "apps.support_documents.services.configuration.call_matias_radian",
            return_value={
                "ok": True,
                "data": {
                    "dataRecords": {
                        "data": [
                            {
                                "id": 10,
                                "type_document_id": 11,
                                "resolution_number": "18760000001",
                                "prefix": "DS",
                                "date_up": "2020-01-01",
                                "active": 1,
                            }
                        ]
                    }
                },
            },
        ):
            sync_ds_software_and_resolutions(self.company)
        cfg = SupportDocumentConfig.objects.get(company=self.company, environment="sandbox")
        self.assertFalse(cfg.ds_active)

        # 3) DS (11) activa SIN NAS (15) -> emitir NAS bloquea 409 sin fallback a DS (11)
        cfg.ds_resolution_number = "18760001101"
        cfg.ds_prefix = "DS"
        cfg.ds_date_up = now.date() + timedelta(days=365)
        cfg.ds_active = True
        cfg.na_resolution_number = ""
        cfg.na_active = False
        cfg.save()

        # HTTP 200 con IsValid="true" pero SIN XmlDocumentKey NO se marca validado
        with patch(
            "apps.support_documents.services.emission.call_matias_radian",
            return_value={
                "ok": True,
                "status_code": 200,
                "data": {"uuid": "remote-no-cuds", "response": {"IsValid": "true", "StatusCode": "00"}},
            },
        ):
            emit_support_document(doc, user=self.user)
        doc.refresh_from_db()
        self.assertEqual(doc.status, SupportDocument.STATUS_REJECTED)
        balance.refresh_from_db()
        self.assertEqual(balance.committed_documents, 0)
        self.assertEqual(balance.consumed_documents, 0)

        # Editar y reintentar el MISMO documento (sin clonar) vía PATCH -> validado y 1 solo consumo de cupo
        original_id = doc.id
        original_uuid = doc.document_uuid
        save_support_document_draft(
            company=self.company,
            instance=doc,
            data={
                "supplier_id": str(sup.id),
                "operation_date": "2026-12-15",
                "lines": [{"description": "Consultoría corregida", "quantity": 1, "unit_price": 50000}],
            },
        )
        with patch(
            "apps.support_documents.services.emission.call_matias_radian",
            return_value={
                "ok": True,
                "status_code": 200,
                "data": {
                    "uuid": "remote-no-cuds",
                    "number": 5,
                    "XmlDocumentKey": "cuds-ok-555",
                    "response": {"IsValid": "true", "StatusCode": "00", "StatusMessage": "Autorizado"},
                },
            },
        ) as mock_ds_patch:
            emit_support_document(doc, user=self.user)
        self.assertEqual(mock_ds_patch.call_args.kwargs["method"], "PATCH")
        self.assertIn("/auto-increment/support-documents/remote-no-cuds", mock_ds_patch.call_args.args[1])
        doc.refresh_from_db()
        self.assertEqual(doc.id, original_id)
        self.assertEqual(doc.document_uuid, original_uuid)
        self.assertEqual(doc.status, SupportDocument.STATUS_VALIDATED)
        balance.refresh_from_db()
        self.assertEqual(balance.consumed_documents, 1)
        self.assertEqual(balance.committed_documents, 0)

        # Documento validado no puede reemitirse (409)
        with self.assertRaises(SupportEmissionError) as ctx_val:
            emit_support_document(doc, user=self.user)
        self.assertEqual(ctx_val.exception.status_code, 409)

        # NAS sin resolución tipo 15 -> 409 sin fallback a DS (11)
        na = create_adjustment_note_draft(
            company=self.company,
            source_document_id=doc.id,
            data={"correction_type": SupportAdjustmentNote.CORRECTION_FULL_CANCELLATION, "discrepancy_description": "Anulación"},
            user=self.user,
        )
        na_payload_no_tax = build_adjustment_note_payload(na)
        self.assertEqual(na_payload_no_tax["legal_monetary_totals"]["tax_exclusive_amount"], "0.00")
        with patch("apps.support_documents.services.configuration.sync_ds_software_and_resolutions", side_effect=RuntimeError("offline")):
            with self.assertRaises(AdjustmentNoteError) as ctx_na:
                emit_adjustment_note(na, user=self.user)
        self.assertEqual(ctx_na.exception.status_code, 409)
        self.assertEqual(ctx_na.exception.code, "na_resolution_missing")
        self.assertEqual(resolve_active_ds_resolution(self.company, NA_TYPE_DOCUMENT_ID, allow_remote=False)["source"], "missing")

        # Habilitar resolución NAS (15), probar timeout (fail-closed verifying), conciliación y PATCH retry
        cfg.na_resolution_number = "18760001501"
        cfg.na_prefix = "NAS"
        cfg.na_active = True
        cfg.save()

        from apps.radian.services.matias_client import RadianIntegrationError
        from apps.support_documents.services.adjustment_notes import reconcile_adjustment_note, update_adjustment_note_draft

        with patch(
            "apps.support_documents.services.adjustment_notes.call_matias_radian",
            side_effect=RadianIntegrationError("Timeout", status_code=0, error_code="TIMEOUT"),
        ):
            with self.assertRaises(AdjustmentNoteError):
                emit_adjustment_note(na, user=self.user)
        na.refresh_from_db()
        self.assertEqual(na.status, SupportDocument.STATUS_VERIFYING)
        # Fail-closed: no permite reemitir mientras esté verificando
        with self.assertRaises(AdjustmentNoteError):
            emit_adjustment_note(na, user=self.user)

        # Ausencia confirmada por GET /documents/{uuid} -> libera a REJECTED para corregir y reintentar mismo registro
        with patch("apps.radian.services.matias_client.resolve_matias_context") as mock_ctx, patch(
            "apps.dian.fiscal_engine.query_matias_status",
            return_value={
                "response": {"ok": True, "status_code": 200, "data": {"success": True, "dataRecord": None}},
                "classification": "uncertain",
                "code": "UNCONFIRMED",
                "extracted": {"raw": {}, "primary": {}},
            },
        ):
            mock_ctx.return_value = (MatiasConnection.objects.get(environment="sandbox"), CompanyProviderLink.objects.get(company=self.company))
            reconcile_adjustment_note(na)
        na.refresh_from_db()
        self.assertEqual(na.status, SupportDocument.STATUS_REJECTED)
        update_adjustment_note_draft(na, data={"discrepancy_description": "Anulación corregida"})
        na.refresh_from_db()
        self.assertEqual(na.discrepancy_description, "Anulación corregida")

        # Rechazo DIAN con shipping_history_uuid y posterior recuperación PATCH sobre la MISMA nota
        na_id = na.id
        na_uuid = na.document_uuid
        with patch(
            "apps.support_documents.services.adjustment_notes.call_matias_radian",
            return_value={
                "ok": True,
                "status_code": 200,
                "data": {
                    "uuid": "remote-na-uuid-1",
                    "response": {"IsValid": "false", "StatusCode": "99", "ErrorMessage": {"string": ["Error temporal NAS"]}},
                },
            },
        ):
            emit_adjustment_note(na, user=self.user)
        na.refresh_from_db()
        self.assertEqual(na.status, SupportDocument.STATUS_REJECTED)
        self.assertEqual(na.remote_uuid, "remote-na-uuid-1")

        with patch(
            "apps.support_documents.services.adjustment_notes.call_matias_radian",
            return_value={
                "ok": True,
                "status_code": 200,
                "data": {
                    "uuid": "remote-na-uuid-1",
                    "number": 2,
                    "XmlDocumentKey": "cuds-na-ok-777",
                    "response": {"IsValid": "true", "StatusCode": "00", "StatusMessage": "Autorizado"},
                },
            },
        ) as mock_na_patch:
            emit_adjustment_note(na, user=self.user)
        self.assertEqual(mock_na_patch.call_args.kwargs["method"], "PATCH")
        self.assertIn("/auto-increment/adjustment-notes/remote-na-uuid-1", mock_na_patch.call_args.args[1])
        na.refresh_from_db()
        self.assertEqual(na.id, na_id)
        self.assertEqual(na.document_uuid, na_uuid)
        self.assertEqual(na.status, SupportDocument.STATUS_VALIDATED)
        self.assertEqual(na.cuds, "cuds-na-ok-777")
        balance.refresh_from_db()
        self.assertEqual(balance.consumed_documents, 1)
        self.assertEqual(balance.committed_documents, 0)

    def test_is_dian_accepted_is_strict_and_rejects_catalog_code_bundle(self):
        from apps.support_documents.services.emission import _is_dian_accepted

        # StatusCode vacío o 90 sin ALREADY_AUTHORIZED_RECOVERED NO se acepta
        ok_empty, _, _ = _is_dian_accepted(
            {"XmlDocumentKey": "cuds-1", "response": {"IsValid": "true", "StatusCode": ""}}
        )
        self.assertFalse(ok_empty)
        ok_90_bare, _, _ = _is_dian_accepted(
            {"XmlDocumentKey": "cuds-1", "response": {"IsValid": "true", "StatusCode": "90"}}
        )
        self.assertFalse(ok_90_bare)
        ok_90_other, _, _ = _is_dian_accepted(
            {
                "XmlDocumentKey": "cuds-1",
                "warnings": [{"code": "ALREADY_AUTHORIZED_OTHER_CONTENT"}],
                "response": {"IsValid": "true", "StatusCode": "90"},
            }
        )
        self.assertFalse(ok_90_other)
        # StatusCode 90 únicamente válido con ALREADY_AUTHORIZED_RECOVERED + CUDS
        ok_90_rec, code_rec, _ = _is_dian_accepted(
            {
                "XmlDocumentKey": "cuds-rec",
                "warnings": [{"code": "ALREADY_AUTHORIZED_RECOVERED"}],
                "response": {"IsValid": "true", "StatusCode": "90"},
            }
        )
        self.assertTrue(ok_90_rec)
        self.assertEqual(code_rec, "90")

        # Reproducción del paquete real de rechazo Sandbox reportado en Bloque 2A
        ok_rej, code_rej, msg_rej = _is_dian_accepted(
            {
                "uuid": "remote-ds-sandbox-err",
                "response": {
                    "IsValid": "false",
                    "StatusCode": "99",
                    "ErrorMessage": {
                        "string": [
                            "Regla: FAD15, Rechazo: COP",
                            "Regla: FAJ43, Rechazo: 31",
                            "Regla: FAJ26, Rechazo: R-99-PN",
                            "Regla: FAJ19, Rechazo: CO",
                            "Regla: FAK20, Rechazo: 13",
                            "Regla: FAK26, Rechazo: R-99-PN",
                            "Regla: FAK19, Rechazo: CO",
                            "Regla: FAV04, Rechazo: ZZ",
                            "Regla: DSAK25, Rechazo: 50001/50",
                            "Regla: FAN03, Rechazo: 10",
                        ]
                    },
                },
            }
        )
        self.assertFalse(ok_rej)
        self.assertEqual(code_rej, "99")
        for marker in ("FAD15", "FAJ43", "DSAK25", "FAN03"):
            self.assertIn(marker, msg_rej)

    def test_ds_payload_normalizes_mobile_integer_description_code_and_fau02_base(self):
        from apps.support_documents.models import SupportDocumentTax
        from apps.support_documents.services.payloads import build_ds_customer_payload, build_support_document_payload

        sup = self._create_supplier(dni="70707070", residence="resident")
        sup.contact.mobile = "+57 310 555 1234"
        sup.contact.save(update_fields=["mobile"])
        cust = build_ds_customer_payload(sup)
        self.assertEqual(cust["mobile"], "3105551234")
        self.assertEqual(cust["country_id"], "45")
        self.assertIsInstance(cust["tax_level_id"], int)

        doc = save_support_document_draft(
            company=self.company,
            data={
                "supplier_id": str(sup.id),
                "operation_date": "2026-12-29",
                "lines": [{"description": "Servicio mixto", "quantity": 1, "unit_price": 10000, "tax_percent": 19}],
            },
        )
        # Simular segundo impuesto sobre la misma línea para confirmar que tax_exclusive_amount no se duplica
        line = doc.lines.first()
        SupportDocumentTax.objects.create(
            document=doc,
            line=line,
            tax_id="4",
            percent=Decimal("8.00"),
            taxable_amount=Decimal("10000.00"),
            tax_amount=Decimal("800.00"),
        )
        payload = build_support_document_payload(doc, resolution_number="18760000001")
        self.assertEqual(payload["currency_id"], 272)
        self.assertEqual(payload["lines"][0]["invoice_period"]["description_code"], 1)
        self.assertEqual(payload["legal_monetary_totals"]["tax_exclusive_amount"], "10000.00")
