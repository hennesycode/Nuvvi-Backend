from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.tenants.models import TenantUser

from .contingency_classifier import MATIAS_CONTINGENCY_CAPABILITIES, FiscalErrorClassifier
from .contingency_monitor import FiscalHealthMonitor
from .contingency_queue import AutomaticTransmissionQueue, ContingencyEngine, DocumentRecoveryService
from .models import (
    ContingencyIncident,
    ContingencyQueueItem,
    FiscalServiceState,
    InvoiceEmissionAttempt,
    MatiasWebhookEvent,
    PaperContingencyInvoice,
    SalesInvoice,
)
from .tests import make_company


class SmartContingencyTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            email=f"qa-{uuid.uuid4().hex[:6]}@nuvvi.cloud",
            password="TestPassword123!",
            full_name="QA User",
        )
        self.superadmin = User.objects.create_user(
            email=f"admin-{uuid.uuid4().hex[:6]}@nuvvi.cloud",
            password="TestPassword123!",
            full_name="Super Admin",
            is_staff=True,
            is_superuser=True,
            admin_role="superadmin",
        )
        self.company = make_company(name=f"ContingenciaQA-{uuid.uuid4().hex[:4]}", environment="sandbox", owner=self.user)
        self.other_company = make_company(name=f"OtraEmpresaQA-{uuid.uuid4().hex[:4]}", environment="production", owner=self.user)
        TenantUser.objects.create(
            tenant=self.company.tenant,
            user=self.user,
            role=TenantUser.Role.OWNER,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _create_invoice(self, *, company=None, status=SalesInvoice.STATUS_UNCERTAIN, number="FEV10"):
        comp = company or self.company
        return SalesInvoice.objects.create(
            company=comp,
            environment=comp.environment,
            prefix="FEV",
            number=number.replace("FEV", ""),
            fiscal_number=number,
            customer_name="Cliente Prueba",
            customer_dni="123456789",
            status=status,
            subtotal_net="100000.00",
            tax_total="19000.00",
            total="119000.00",
            created_by=self.user,
        )

    def test_classifier_rules_and_fail_closed_type_04(self):
        self.assertFalse(MATIAS_CONTINGENCY_CAPABILITIES["type_04_auto_emission"])
        self.assertTrue(MATIAS_CONTINGENCY_CAPABILITIES["queue_and_reconcile"])

        c_dian_status = FiscalErrorClassifier.classify(http_status=503, provider_code="DIAN_STATUS_UNAVAILABLE")
        self.assertTrue(c_dian_status.reconcile_first)
        self.assertFalse(c_dian_status.affects_dian_health)
        self.assertEqual(c_dian_status.dian_protocol, "2m_3x")

        c_possibly = FiscalErrorClassifier.classify(http_status=500, provider_code="DOCUMENT_POSSIBLY_SENT")
        self.assertTrue(c_possibly.reconcile_first)

        c_timeout = FiscalErrorClassifier.classify(http_status=504, is_timeout=True)
        self.assertEqual(c_timeout.category, "dian_timeout")
        self.assertTrue(c_timeout.affects_dian_health)
        self.assertEqual(c_timeout.dian_protocol, "2m_3x")

        c_401 = FiscalErrorClassifier.classify(http_status=401, message="Unauthorized")
        self.assertFalse(c_401.retryable)
        self.assertTrue(c_401.user_action_required)
        self.assertFalse(c_401.affects_dian_health)

        c_422 = FiscalErrorClassifier.classify(http_status=422, message="Invalid NIT")
        self.assertEqual(c_422.category, "fiscal_rejected")
        self.assertFalse(c_422.retryable)

    def test_health_monitor_hysteresis_and_redis_fallback(self):
        cls_timeout = FiscalErrorClassifier.classify(http_status=504, is_timeout=True)
        # 1st failure -> degraded, no outage incident
        st1 = FiscalHealthMonitor.record_failure(FiscalServiceState.SERVICE_DIAN, "sandbox", classification=cls_timeout)
        self.assertEqual(st1.status, FiscalServiceState.STATUS_DEGRADED)
        self.assertEqual(ContingencyIncident.objects.filter(status=ContingencyIncident.STATUS_ACTIVE).count(), 0)

        # 2nd failure -> unstable
        st2 = FiscalHealthMonitor.record_failure(FiscalServiceState.SERVICE_DIAN, "sandbox", classification=cls_timeout)
        self.assertEqual(st2.status, FiscalServiceState.STATUS_UNSTABLE)

        # 3rd failure -> outage + global incident created
        st3 = FiscalHealthMonitor.record_failure(FiscalServiceState.SERVICE_DIAN, "sandbox", classification=cls_timeout)
        self.assertEqual(st3.status, FiscalServiceState.STATUS_OUTAGE)
        self.assertEqual(ContingencyIncident.objects.filter(status=ContingencyIncident.STATUS_ACTIVE).count(), 1)

        # Simulate Redis restart / cache clear -> snapshot hydrates from MySQL
        cache.clear()
        snap = FiscalHealthMonitor.get_service_snapshot(FiscalServiceState.SERVICE_DIAN, "sandbox")
        self.assertEqual(snap["status"], FiscalServiceState.STATUS_OUTAGE)

        # 1st success -> recovering; 2nd success -> operational & resolves incident
        rec1 = FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_DIAN, "sandbox")
        self.assertEqual(rec1.status, FiscalServiceState.STATUS_RECOVERING)
        rec2 = FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_DIAN, "sandbox")
        self.assertEqual(rec2.status, FiscalServiceState.STATUS_OPERATIONAL)
        self.assertEqual(ContingencyIncident.objects.filter(status=ContingencyIncident.STATUS_ACTIVE).count(), 0)
        self.assertEqual(ContingencyIncident.objects.filter(status=ContingencyIncident.STATUS_RESOLVED).count(), 1)

    def test_idempotent_enqueue_and_reconcile_first_recovery(self):
        inv = self._create_invoice()
        attempt = InvoiceEmissionAttempt.objects.create(
            invoice=inv,
            company=self.company,
            environment="sandbox",
            document_uuid=uuid.uuid4(),
            matias_uuid="matias-uuid-123",
            status=InvoiceEmissionAttempt.STATUS_UNCERTAIN,
        )
        cls_err = FiscalErrorClassifier.classify(http_status=503, provider_code="DIAN_STATUS_UNAVAILABLE")

        q1 = ContingencyEngine.enqueue_from_failure(
            company=self.company,
            environment="sandbox",
            document_kind=ContingencyQueueItem.KIND_INVOICE,
            invoice=inv,
            attempt_id=str(attempt.pk),
            idempotency_key=str(attempt.document_uuid),
            classification=cls_err,
        )
        q2 = ContingencyEngine.enqueue_from_failure(
            company=self.company,
            environment="sandbox",
            document_kind=ContingencyQueueItem.KIND_INVOICE,
            invoice=inv,
            attempt_id=str(attempt.pk),
            idempotency_key=str(attempt.document_uuid),
            classification=cls_err,
        )
        self.assertEqual(q1.id, q2.id)
        self.assertEqual(ContingencyQueueItem.objects.filter(invoice=inv).count(), 1)

        def fake_reconcile(attempt_id, actor=None):
            SalesInvoice.objects.filter(pk=inv.pk).update(status=SalesInvoice.STATUS_VALIDATED)
            InvoiceEmissionAttempt.objects.filter(pk=attempt_id).update(status=InvoiceEmissionAttempt.STATUS_VALIDATED)

        with patch("apps.invoicing.emission.reconcile_attempt", side_effect=fake_reconcile) as mock_rec, patch(
            "apps.invoicing.emission.process_attempt"
        ) as mock_proc:
            res = DocumentRecoveryService.recover_item(q1.id, force=True, actor=self.user)

        self.assertEqual(res["status"], "regularized")
        mock_rec.assert_called_once()
        mock_proc.assert_not_called()
        q1.refresh_from_db()
        self.assertEqual(q1.status, ContingencyQueueItem.STATUS_REGULARIZED)

    def test_stale_lock_recovery_and_deadline_priority(self):
        inv = self._create_invoice(number="FEV11")
        now = timezone.now()
        item = ContingencyQueueItem.objects.create(
            company=self.company,
            environment="sandbox",
            document_kind=ContingencyQueueItem.KIND_INVOICE,
            invoice=inv,
            status=ContingencyQueueItem.STATUS_PROCESSING,
            locked_by="dead-worker",
            locked_at=now - timedelta(minutes=10),
            next_retry_at=now - timedelta(minutes=1),
            deadline_at=now + timedelta(hours=3),
            priority=50,
        )
        with patch.object(DocumentRecoveryService, "recover_item", return_value={"status": "retrying"}) as mock_rec:
            stats = AutomaticTransmissionQueue.process_due_items(batch_size=10, company=self.company)
        self.assertEqual(stats["checked"], 1)
        mock_rec.assert_called_once_with(item.id, worker_id="celery-beat")
        item.refresh_from_db()
        self.assertEqual(item.priority, 100)

    def test_synthetic_100_queue_load_processing(self):
        now = timezone.now()
        items = []
        for idx in range(100):
            inv = self._create_invoice(number=f"FEV{100 + idx}", status=SalesInvoice.STATUS_VALIDATED)
            items.append(
                ContingencyQueueItem(
                    company=self.company,
                    environment="sandbox",
                    document_kind=ContingencyQueueItem.KIND_INVOICE,
                    invoice=inv,
                    status=ContingencyQueueItem.STATUS_QUEUED,
                    next_retry_at=now - timedelta(seconds=5),
                    deadline_at=now + timedelta(hours=40),
                )
            )
        ContingencyQueueItem.objects.bulk_create(items)

        total_reg = 0
        for _ in range(5):
            stats = AutomaticTransmissionQueue.process_due_items(batch_size=20, company=self.company)
            total_reg += stats["regularized"]
        self.assertEqual(total_reg, 100)
        self.assertEqual(
            ContingencyQueueItem.objects.filter(company=self.company, status=ContingencyQueueItem.STATUS_REGULARIZED).count(),
            100,
        )

    @override_settings(MATIAS_WEBHOOK_SECRET="whsec_test_secret_123", CELERY_TASK_ALWAYS_EAGER=True)
    def test_webhook_hmac_verification_and_deduplication(self):
        inv = self._create_invoice(number="FEV200")
        attempt = InvoiceEmissionAttempt.objects.create(
            invoice=inv,
            company=self.company,
            environment="sandbox",
            document_uuid=uuid.uuid4(),
            matias_uuid="matias-doc-uuid-200",
            status=InvoiceEmissionAttempt.STATUS_UNCERTAIN,
        )
        payload = {"id": "evt_001", "type": "document.accepted", "data": {"uuid": "matias-doc-uuid-200"}}
        raw = json.dumps(payload).encode("utf-8")
        bad_client = APIClient()

        # Invalid signature -> 401
        r_bad = bad_client.post(
            "/api/webhooks/matias/",
            data=raw,
            content_type="application/json",
            HTTP_X_WEBHOOK_SIGNATURE="deadbeef",
            HTTP_X_WEBHOOK_ID="evt_001",
            HTTP_X_WEBHOOK_EVENT="document.accepted",
        )
        self.assertEqual(r_bad.status_code, 401)

        sig = hmac.new(b"whsec_test_secret_123", raw, hashlib.sha256).hexdigest()

        def fake_reconcile(attempt_id, actor=None):
            SalesInvoice.objects.filter(pk=inv.pk).update(status=SalesInvoice.STATUS_VALIDATED)

        with patch("apps.invoicing.emission.reconcile_attempt", side_effect=fake_reconcile):
            r_ok = bad_client.post(
                "/api/webhooks/matias/",
                data=raw,
                content_type="application/json",
                HTTP_X_WEBHOOK_SIGNATURE=sig,
                HTTP_X_WEBHOOK_ID="evt_001",
                HTTP_X_WEBHOOK_EVENT="document.accepted",
            )
            self.assertEqual(r_ok.status_code, 200)
            self.assertFalse(r_ok.data["duplicate"])

            # Duplicate X-Webhook-Id -> ignored idempotently
            r_dup = bad_client.post(
                "/api/webhooks/matias/",
                data=raw,
                content_type="application/json",
                HTTP_X_WEBHOOK_SIGNATURE=sig,
                HTTP_X_WEBHOOK_ID="evt_001",
                HTTP_X_WEBHOOK_EVENT="document.accepted",
            )
            self.assertEqual(r_dup.status_code, 200)
            self.assertTrue(r_dup.data["duplicate"])
        self.assertEqual(MatiasWebhookEvent.objects.filter(event_id="evt_001").count(), 1)

    def test_portal_paper_type03_and_admin_isolation(self):
        # Register type 03 paper invoice
        resp = self.client.post(
            f"/api/invoicing/contingency/paper-invoices/?company_id={self.company.id}",
            {
                "contingency_prefix": "CONT",
                "contingency_number": "0001",
                "reason": "Falla de fluido eléctrico / conectividad local",
                "customer_name": "Comprador Papel SAS",
                "customer_document": "800123456",
                "subtotal": "50000",
                "tax_amount": "9500",
                "total": "59500",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(PaperContingencyInvoice.objects.filter(company=self.company).count(), 1)

        # Duplicate prefix + number -> 409
        resp_dup = self.client.post(
            f"/api/invoicing/contingency/paper-invoices/?company_id={self.company.id}",
            {
                "contingency_prefix": "CONT",
                "contingency_number": "0001",
                "reason": "Duplicado",
                "customer_name": "Comprador Papel SAS",
                "total": "59500",
            },
            format="json",
        )
        self.assertEqual(resp_dup.status_code, 409)

        # Non-superadmin blocked from admin global overview
        r_forbidden = self.client.get("/api/invoicing/admin/contingency-overview/")
        self.assertEqual(r_forbidden.status_code, 403)

        admin_client = APIClient()
        admin_client.force_authenticate(user=self.superadmin)
        r_admin = admin_client.get("/api/invoicing/admin/contingency-overview/")
        self.assertEqual(r_admin.status_code, 200)
        self.assertIn("environments", r_admin.data)

    def test_full_autonomous_recovery_cycle_without_manual_buttons(self):
        from apps.audit.models import AuditLog

        inv = self._create_invoice(number="FEV301", status=SalesInvoice.STATUS_PREPARED)
        attempt = InvoiceEmissionAttempt.objects.create(
            invoice=inv,
            company=self.company,
            environment="sandbox",
            document_uuid=uuid.uuid4(),
            status=InvoiceEmissionAttempt.STATUS_QUEUED,
        )
        cls_timeout = FiscalErrorClassifier.classify(http_status=504, is_timeout=True)

        # Simulate 3 consecutive DIAN timeouts -> OUTAGE + incident + queued doc
        for _ in range(3):
            item = ContingencyEngine.enqueue_from_failure(
                company=self.company,
                environment="sandbox",
                document_kind=ContingencyQueueItem.KIND_INVOICE,
                invoice=inv,
                attempt_id=str(attempt.pk),
                idempotency_key=str(attempt.document_uuid),
                classification=cls_timeout,
            )

        self.assertEqual(item.metadata.get("deadline_basis"), "dian_restoration_48h")
        self.assertEqual(
            ContingencyIncident.objects.filter(environment="sandbox", status=ContingencyIncident.STATUS_ACTIVE).count(),
            1,
        )
        self.assertTrue(AuditLog.objects.filter(action="contingency.outage_detected").exists())

        # Now service recovers -> immediate dispatch triggered ONCE via Redis dedup lock
        with patch("apps.invoicing.tasks.process_contingency_queue_task.delay") as mock_delay, self.captureOnCommitCallbacks(
            execute=True
        ):
            FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_DIAN, "sandbox")
            FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_DIAN, "sandbox")

        mock_delay.assert_called_once()
        self.assertEqual(
            ContingencyIncident.objects.filter(environment="sandbox", status=ContingencyIncident.STATUS_RESOLVED).count(),
            1,
        )
        self.assertTrue(AuditLog.objects.filter(action="contingency.service_recovered").exists())

        # Reconcile/process runs automatically and validates invoice without duplicates
        def fake_process(attempt_id, actor=None):
            SalesInvoice.objects.filter(pk=inv.pk).update(status=SalesInvoice.STATUS_VALIDATED)
            InvoiceEmissionAttempt.objects.filter(pk=attempt_id).update(status=InvoiceEmissionAttempt.STATUS_VALIDATED)

        item.next_retry_at = timezone.now() - timedelta(seconds=1)
        item.save(update_fields=["next_retry_at"])
        with patch("apps.invoicing.emission.process_attempt", side_effect=fake_process) as mock_proc:
            stats = AutomaticTransmissionQueue.process_due_items(batch_size=10, environment="sandbox")
        self.assertEqual(stats["regularized"], 1)
        mock_proc.assert_called_once()

    def test_multi_company_webhook_isolation_and_test_endpoint(self):
        from apps.dian.matias_service import encrypt_secret
        from apps.dian.models import MatiasConnection
        from .models import MatiasWebhookSubscription

        conn = MatiasConnection.objects.create(
            environment="sandbox",
            base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
            encrypted_access_token=encrypt_secret("tok_sandbox"),
            enabled=True,
        )
        sub = MatiasWebhookSubscription.objects.create(
            company=self.company,
            connection=conn,
            environment="sandbox",
            matias_webhook_id="wh_123",
            name="Webhook Sandbox QA",
            callback_url="https://api.nuvvi.cloud/api/webhooks/matias/",
            encrypted_secret=encrypt_secret("whsec_company_sandbox"),
            active=True,
            created_by=self.user,
        )

        # Create a PRODUCTION invoice in other_company with same fake uuid -> sandbox webhook MUST NOT touch it
        prod_inv = self._create_invoice(company=self.other_company, number="FEV401", status=SalesInvoice.STATUS_UNCERTAIN)
        InvoiceEmissionAttempt.objects.create(
            invoice=prod_inv,
            company=self.other_company,
            environment="production",
            document_uuid=uuid.uuid4(),
            matias_uuid="shared-uuid-401",
            status=InvoiceEmissionAttempt.STATUS_UNCERTAIN,
        )

        payload = {"id": "evt_iso_1", "type": "document.accepted", "data": {"uuid": "shared-uuid-401"}}
        raw = json.dumps(payload).encode("utf-8")
        sig = hmac.new(b"whsec_company_sandbox", raw, hashlib.sha256).hexdigest()
        anon = APIClient()

        # Mismatched X-Webhook-Id vs payload.id -> 400
        r_mismatch = anon.post(
            f"/api/webhooks/matias/{sub.id}/",
            data=raw,
            content_type="application/json",
            HTTP_X_WEBHOOK_SIGNATURE=sig,
            HTTP_X_WEBHOOK_ID="evt_wrong",
            HTTP_X_WEBHOOK_EVENT="document.accepted",
        )
        self.assertEqual(r_mismatch.status_code, 400)

        with override_settings(CELERY_TASK_ALWAYS_EAGER=True), patch(
            "apps.invoicing.emission.reconcile_attempt"
        ) as mock_rec:
            r_ok = anon.post(
                f"/api/webhooks/matias/{sub.id}/",
                data=raw,
                content_type="application/json",
                HTTP_X_WEBHOOK_SIGNATURE=sig,
                HTTP_X_WEBHOOK_ID="evt_iso_1",
                HTTP_X_WEBHOOK_EVENT="document.accepted",
            )
            self.assertEqual(r_ok.status_code, 200)
            mock_rec.assert_not_called()

        # Test MATIAS /webhooks/{id}/test endpoint without exposing secret
        with patch(
            "apps.invoicing.views_contingency.matias_request",
            return_value={"ok": True, "status_code": 200, "data": {"sent": True}},
        ) as mock_matias:
            r_test = self.client.post(
                f"/api/invoicing/contingency/webhooks/{sub.id}/test/?company_id={self.company.id}"
            )
        self.assertEqual(r_test.status_code, 200)
        self.assertEqual(r_test.data["webhook"]["last_test_status"], "ok")
        self.assertNotIn("encrypted_secret", r_test.data["webhook"])
        mock_matias.assert_called_once()

    def test_type_03_paper_regularization_no_double_stock_deduction(self):
        paper = PaperContingencyInvoice.objects.create(
            company=self.company,
            environment="sandbox",
            contingency_prefix="CONT",
            contingency_number="0099",
            issued_at=timezone.now(),
            reason="Falla eléctrica local",
            customer_name="Cliente Talonario",
            customer_document="900555666",
            subtotal="80000.00",
            tax_amount="15200.00",
            total="95200.00",
            created_by=self.user,
        )
        r = self.client.post(
            f"/api/invoicing/contingency/paper-invoices/{paper.id}/regularize/?company_id={self.company.id}"
        )
        self.assertEqual(r.status_code, 200)
        paper.refresh_from_db()
        self.assertEqual(paper.status, PaperContingencyInvoice.STATUS_LINKED)
        self.assertIsNotNone(paper.electronic_invoice)
        self.assertTrue(paper.electronic_invoice.customer_snapshot.get("skip_inventory_deduction"))
        self.assertEqual(paper.electronic_invoice.customer_snapshot.get("contingency_type"), "03")

        # Calling regularize again is idempotent
        r2 = self.client.post(
            f"/api/invoicing/contingency/paper-invoices/{paper.id}/regularize/?company_id={self.company.id}"
        )
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.data.get("already_linked"))

    def test_synthetic_1000_queue_load_benchmark(self):
        import time
        import tracemalloc

        now = timezone.now()
        invoices = [
            SalesInvoice(
                company=self.company,
                environment="sandbox",
                prefix="FEV",
                number=str(1000 + idx),
                fiscal_number=f"FEV{1000 + idx}",
                customer_name="Cliente Carga",
                customer_dni="123456789",
                status=SalesInvoice.STATUS_VALIDATED,
                subtotal_net="10000.00",
                tax_total="1900.00",
                total="11900.00",
                created_by=self.user,
            )
            for idx in range(1000)
        ]
        SalesInvoice.objects.bulk_create(invoices, batch_size=250)
        created_invoices = list(
            SalesInvoice.objects.filter(company=self.company, prefix="FEV", fiscal_number__startswith="FEV1").order_by("number")
        )
        items = [
            ContingencyQueueItem(
                company=self.company,
                environment="sandbox",
                document_kind=ContingencyQueueItem.KIND_INVOICE,
                invoice=inv,
                status=ContingencyQueueItem.STATUS_QUEUED,
                priority=100 if idx < 50 else 50,
                next_retry_at=now - timedelta(seconds=5),
                deadline_at=now + timedelta(hours=40),
            )
            for idx, inv in enumerate(created_invoices)
        ]
        ContingencyQueueItem.objects.bulk_create(items, batch_size=250)

        tracemalloc.start()
        t0 = time.perf_counter()
        total_reg = 0
        for _ in range(20):
            stats = AutomaticTransmissionQueue.process_due_items(batch_size=50, company=self.company)
            total_reg += stats["regularized"]
        elapsed = time.perf_counter() - t0
        _curr_mem, peak_mem = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        self.assertEqual(total_reg, 1000)
        self.assertEqual(
            ContingencyQueueItem.objects.filter(company=self.company, status=ContingencyQueueItem.STATUS_REGULARIZED).count(),
            1000,
        )
        # Verify new sale continuity while queue operated
        new_sale = self._create_invoice(number="FEV9999", status=SalesInvoice.STATUS_DRAFT)
        self.assertIsNotNone(new_sale.id)
        print(
            f"\n[LOAD_1000] regularized={total_reg} elapsed={elapsed:.2f}s peak_mem={peak_mem / (1024 * 1024):.2f}MB"
        )

    def test_commercial_overview_and_unsafe_cancellation_blocked(self):
        inv = self._create_invoice(number="FEV777", status=SalesInvoice.STATUS_UNCERTAIN)
        item = ContingencyQueueItem.objects.create(
            company=self.company,
            environment="sandbox",
            document_kind=ContingencyQueueItem.KIND_INVOICE,
            invoice=inv,
            status=ContingencyQueueItem.STATUS_PENDING_RECONCILIATION,
        )
        r = self.client.get(f"/api/invoicing/contingency/overview/?company_id={self.company.id}")
        self.assertEqual(r.status_code, 200)
        q_item = next(i for i in r.data["queue_items"] if i["id"] == str(item.id))
        self.assertEqual(q_item["commercial_status"], "verifying")
        self.assertEqual(q_item["commercial_status_label"], "Verificando")
        self.assertFalse(q_item["can_cancel"])
        self.assertTrue(len(q_item["timeline"]) >= 3)

        # Unsafe cancellation of pending_reconciliation / uncertain item -> 409 Conflict
        r_cancel = self.client.post(
            f"/api/invoicing/contingency/queue/{item.id}/action/?company_id={self.company.id}",
            {"action": "cancel"},
            format="json",
        )
        self.assertEqual(r_cancel.status_code, 409)

    def test_smart_resolution_missing_attempt_counters_and_roles(self):
        from .smart_resolution import SmartResolutionService

        # 1. Missing attempt on untransmitted invoice -> factual failed timeline + safe recover_operation
        inv_safe = SalesInvoice.objects.create(
            company=self.company,
            environment="sandbox",
            customer_name="Cliente Sin Intento",
            customer_dni="900111222",
            status=SalesInvoice.STATUS_UNCERTAIN,
            subtotal_net="50000.00",
            tax_total="9500.00",
            total="59500.00",
            created_by=self.user,
        )
        q_safe = ContingencyQueueItem.objects.create(
            company=self.company,
            environment="sandbox",
            document_kind=ContingencyQueueItem.KIND_INVOICE,
            invoice=inv_safe,
            status=ContingencyQueueItem.STATUS_REQUIRES_ATTENTION,
            last_error_code="ATTEMPT_MISSING",
        )
        # Running recover_item repeatedly on ATTEMPT_MISSING must NEVER exceed max_retries
        for _ in range(15):
            DocumentRecoveryService.recover_item(q_safe.id, force=True)
        q_safe.refresh_from_db()
        self.assertLessEqual(q_safe.retry_count, q_safe.max_retries)

        diag = SmartResolutionService.diagnose(q_safe, include_technical=True)
        self.assertEqual(diag["problem_code"], "MISSING_EMISSION_ATTEMPT_SAFE")
        self.assertEqual(diag["responsible"], "nuvvi")
        self.assertEqual(diag["recommended_action"]["id"], "recover_operation")

        timeline = SmartResolutionService.build_real_timeline(q_safe)
        attempt_step = next(s for s in timeline if s["key"] == "emission_attempt")
        self.assertEqual(attempt_step["state"], "failed")
        self.assertEqual(attempt_step["label"], "Registro de emisión no encontrado")

        # 2. Missing attempt when fiscal_number exists -> escalates to support & blocks recover_operation
        inv_unc = self._create_invoice(number="FEV888", status=SalesInvoice.STATUS_UNCERTAIN)
        q_unc = ContingencyQueueItem.objects.create(
            company=self.company,
            environment="sandbox",
            document_kind=ContingencyQueueItem.KIND_INVOICE,
            invoice=inv_unc,
            status=ContingencyQueueItem.STATUS_REQUIRES_ATTENTION,
        )
        diag_unc = SmartResolutionService.diagnose(q_unc)
        self.assertEqual(diag_unc["problem_code"], "MISSING_EMISSION_ATTEMPT_UNCERTAIN")
        self.assertEqual(diag_unc["responsible"], "support")
        res_blocked = SmartResolutionService.execute_action(q_unc, "recover_operation", actor=self.user, company=self.company)
        self.assertEqual(res_blocked["status"], "blocked")

        # 3. Admin & User diagnoses
        att_cert = InvoiceEmissionAttempt.objects.create(
            invoice=inv_unc,
            company=self.company,
            environment="sandbox",
            document_uuid=uuid.uuid4(),
            status=InvoiceEmissionAttempt.STATUS_FAILED,
        )
        q_cert = ContingencyQueueItem.objects.create(
            company=self.company,
            environment="sandbox",
            document_kind=ContingencyQueueItem.KIND_INVOICE,
            invoice=inv_unc,
            attempt_id=str(att_cert.pk),
            status=ContingencyQueueItem.STATUS_REQUIRES_ATTENTION,
            failure_category="config_error",
            last_error_message="Certificado digital vencido",
        )
        self.assertEqual(SmartResolutionService.diagnose(q_cert)["responsible"], "admin")
        self.assertEqual(SmartResolutionService.diagnose(q_cert)["recommended_action"]["id"], "update_certificate")

        q_cert.failure_category = "fiscal_rejected"
        q_cert.last_error_message = "El NIT del cliente no es válido"
        q_cert.save()
        self.assertEqual(SmartResolutionService.diagnose(q_cert)["responsible"], "user")
        self.assertEqual(SmartResolutionService.diagnose(q_cert)["recommended_action"]["id"], "fix_invoice")

        # 4. Reconciliation checks increment reconciliation_checks without inflating transmission retry_count
        q_rec = ContingencyQueueItem.objects.create(
            company=self.company,
            environment="sandbox",
            document_kind=ContingencyQueueItem.KIND_INVOICE,
            invoice=inv_unc,
            attempt_id=str(att_cert.pk),
            status=ContingencyQueueItem.STATUS_PENDING_RECONCILIATION,
            retry_count=12,
            max_retries=12,
        )
        DocumentRecoveryService._schedule_retry_or_attention(
            q_rec,
            error_code="DIAN_STATUS_UNAVAILABLE",
            error_message="Pendiente",
            counter_kind="reconcile",
            has_remote_uuid=True,
        )
        q_rec.refresh_from_db()
        self.assertEqual(q_rec.retry_count, 12)
        self.assertEqual(q_rec.metadata["reconciliation_checks"], 1)
        self.assertEqual(q_rec.status, ContingencyQueueItem.STATUS_PENDING_RECONCILIATION)

    def test_persistent_fiscal_review_request_diagnostic_and_admin_workflow(self):
        from .models import FiscalReviewRequest

        inv = self._create_invoice(number="FEV950", status=SalesInvoice.STATUS_UNCERTAIN)
        item = ContingencyQueueItem.objects.create(
            company=self.company,
            environment="sandbox",
            document_kind=ContingencyQueueItem.KIND_INVOICE,
            invoice=inv,
            status=ContingencyQueueItem.STATUS_REQUIRES_ATTENTION,
        )

        # 1. Execute diagnostic via API -> visible checks & outcome persisted
        r_diag = self.client.post(
            f"/api/invoicing/contingency/queue/{item.id}/action/?company_id={self.company.id}",
            {"action": "run_diagnostic"},
            format="json",
        )
        self.assertEqual(r_diag.status_code, 200)
        self.assertIn("checks_performed", r_diag.data["result"]["last_diagnostic"])
        self.assertIsNotNone(r_diag.data["item"]["diagnosis"]["last_diagnostic"])

        # 2. Request review -> creates persistent FiscalReviewRequest (REV-...)
        r_req1 = self.client.post(
            f"/api/invoicing/contingency/queue/{item.id}/action/?company_id={self.company.id}",
            {"action": "request_support"},
            format="json",
        )
        self.assertEqual(r_req1.status_code, 200)
        self.assertEqual(r_req1.data["result"]["status"], "created")
        ref = r_req1.data["result"]["reference"]
        self.assertTrue(ref.startswith("REV-"))
        self.assertEqual(r_req1.data["item"]["diagnosis"]["recommended_action"]["id"], "view_review_request")

        # 3. Duplicate request_support -> does NOT create a second record
        r_req2 = self.client.post(
            f"/api/invoicing/contingency/queue/{item.id}/action/?company_id={self.company.id}",
            {"action": "request_support"},
            format="json",
        )
        self.assertEqual(r_req2.status_code, 200)
        self.assertEqual(r_req2.data["result"]["status"], "already_exists")
        self.assertEqual(FiscalReviewRequest.objects.filter(queue_item=item).count(), 1)

        # 4. Non-admin cannot access admin review list; superadmin can assign and resolve
        self.assertEqual(self.client.get("/api/invoicing/admin/review-requests/").status_code, 403)

        admin_client = APIClient()
        admin_client.force_authenticate(user=self.superadmin)
        r_list = admin_client.get("/api/invoicing/admin/review-requests/")
        self.assertEqual(r_list.status_code, 200)
        self.assertEqual(len(r_list.data["results"]), 1)
        rev_id = r_list.data["results"][0]["id"]

        r_assign = admin_client.post(
            f"/api/invoicing/admin/review-requests/{rev_id}/action/",
            {"action": "assign_to_me"},
            format="json",
        )
        self.assertEqual(r_assign.status_code, 200)
        self.assertEqual(r_assign.data["review_request"]["status"], FiscalReviewRequest.STATUS_IN_REVIEW)

        r_resolve = admin_client.post(
            f"/api/invoicing/admin/review-requests/{rev_id}/action/",
            {"action": "resolve", "notes": "Validado caso sintético QA sin transmisión previa."},
            format="json",
        )
        self.assertEqual(r_resolve.status_code, 200)
        self.assertEqual(r_resolve.data["review_request"]["status"], FiscalReviewRequest.STATUS_RESOLVED)
        # Must NEVER fake invoice validation
        inv.refresh_from_db()
        self.assertEqual(inv.status, SalesInvoice.STATUS_UNCERTAIN)
