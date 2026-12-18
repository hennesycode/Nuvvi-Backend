from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from apps.companies.models import Company, CompanyProviderLink
from apps.dian.models import MatiasDocumentOperation
from apps.plans.models import Plan
from apps.subscriptions.models import Subscription
from apps.tenants.models import Tenant
from .models import (
    DocumentConsumptionRule, DocumentUsageRecord, ProviderCapacityPool,
    SubscriptionModuleBalance,
)
from .services import (
    check_capacity_for_commitment, record_document_usage,
    record_verified_dian_usage,
)
from .serializers import SubscriptionModuleBalanceSerializer


class ProviderCapacityTests(TestCase):
    def test_unverified_or_untracked_provider_period_blocks_commitment(self):
        with self.assertRaises(ValidationError):
            check_capacity_for_commitment(1)

    def test_4500_document_commitment_is_the_maximum_sellable_amount(self):
        now = timezone.now()
        pool, _ = ProviderCapacityPool.objects.get_or_create(provider="matias")
        pool.capacity_verified = True
        pool.provider_period_starts_at = now - timedelta(days=1)
        pool.provider_period_ends_at = now + timedelta(days=365)
        pool.verification_notes = "Capacidad y calendario verificados con el proveedor."
        pool.save()
        result = check_capacity_for_commitment(4500)
        self.assertTrue(result["can_commit"])
        with self.assertRaises(ValidationError):
            check_capacity_for_commitment(4501)


class DocumentConsumptionTests(TestCase):
    def setUp(self):
        now = timezone.now()
        self.tenant = Tenant.objects.create(name="Empresa de prueba", nit="900123456")
        self.company = Company.objects.create(
            tenant=self.tenant, legal_name="Empresa de prueba SAS", nit=self.tenant.nit,
            email="billing-test@example.com", owner_first_name="Test", owner_last_name="User",
            country_id="CO", city_id="BOG", address="Calle 1", mobile="3001234567",
        )
        plan = Plan.objects.create(code="test-billing", name="Plan de prueba")
        subscription = Subscription.objects.create(
            tenant=self.tenant, plan=plan, status=Subscription.Status.ACTIVE,
            billing_cycle=Subscription.BillingCycle.MONTHLY,
            current_period_start=now - timedelta(minutes=1),
            current_period_end=now + timedelta(days=30),
        )
        self.balance = SubscriptionModuleBalance.objects.create(
            subscription=subscription, tenant=self.tenant, company=self.company,
            company_nit_snapshot=self.tenant.nit,
            module=SubscriptionModuleBalance.Module.INVOICING, quota=10,
            committed_documents=10, period_starts_at=now - timedelta(minutes=1),
            period_ends_at=now + timedelta(days=30),
        )
        self.link = CompanyProviderLink.objects.create(company=self.company)
        self.rule, _ = DocumentConsumptionRule.objects.get_or_create(document_type="invoice")
        self.rule.provider_counts_as_consumption = True
        self.rule.confirmed_with_provider = True
        self.rule.confirmation_notes = "Confirmado por MATIAS."
        self.rule.save()
        self.pool, _ = ProviderCapacityPool.objects.get_or_create(provider="matias")

    def make_operation(self, *, balance=None, company=None):
        return MatiasDocumentOperation.objects.create(
            company=company or self.company, provider_link=self.link,
            balance=balance or self.balance,
            idempotency_key=f"operation-{MatiasDocumentOperation.objects.count() + 1}",
            document_type="invoice", endpoint="/invoice", request_payload={"test": True},
        )

    @staticmethod
    def accepted_response():
        return {"response": {"IsValid": "true", "StatusCode": "00", "XmlDocumentKey": "key-1"}}

    def test_balance_quota_and_scope_cannot_be_changed_in_place(self):
        serializer = SubscriptionModuleBalanceSerializer(self.balance, data={"quota": 50}, partial=True)
        self.assertFalse(serializer.is_valid())
        self.assertIn("quota", serializer.errors)

    def test_balance_cannot_mix_subscription_and_tenant(self):
        another_tenant = Tenant.objects.create(name="Otra cuenta", nit="900999111")
        serializer = SubscriptionModuleBalanceSerializer(data={
            "subscription": self.balance.subscription_id, "tenant": another_tenant.pk,
            "company_nit_snapshot": another_tenant.nit,
            "module": SubscriptionModuleBalance.Module.INVOICING,
            "quota": 1, "committed_documents": 1,
            "period_starts_at": timezone.now().isoformat(),
            "period_ends_at": (timezone.now() + timedelta(days=30)).isoformat(),
        })
        self.assertFalse(serializer.is_valid())
        self.assertIn("tenant", serializer.errors)

    def test_manual_or_nonaccepted_response_cannot_create_usage(self):
        operation = self.make_operation()
        for response in (
            {},
            {"response": {"IsValid": "true", "StatusCode": "01"}},
            {"response": {"IsValid": True, "StatusCode": "00"}},
        ):
            with self.subTest(response=response), self.assertRaises(ValidationError):
                record_verified_dian_usage(operation_id=operation.pk, dian_response=response)
        with self.assertRaises(ValidationError):
            record_document_usage(
                balance_id=self.balance.pk, tenant_id=self.tenant.pk,
                company_nit=self.tenant.nit, document_type="invoice",
                operation_identifier="manual-input",
            )
        self.assertFalse(DocumentUsageRecord.objects.exists())

    def test_accepted_persisted_operation_is_idempotent_and_consumes_once(self):
        operation = self.make_operation()
        with patch.object(Subscription, "has_paid_access_at", return_value=True, create=True):
            first, created = record_verified_dian_usage(
                operation_id=operation.pk, dian_response=self.accepted_response(),
            )
            retry, retry_created = record_verified_dian_usage(
                operation_id=operation.pk, dian_response=self.accepted_response(),
            )
        self.balance.refresh_from_db()
        self.assertTrue(created)
        self.assertFalse(retry_created)
        self.assertEqual(first.pk, retry.pk)
        self.assertEqual(first.operation_identifier, f"matias:{operation.pk}")
        self.assertEqual(self.balance.consumed_documents, 1)

    def test_effective_commercial_payment_coverage_is_required(self):
        operation = self.make_operation()
        with patch.object(Subscription, "has_paid_access_at", return_value=False, create=True) as paid_access:
            with self.assertRaises(ValidationError):
                record_verified_dian_usage(operation_id=operation.pk, dian_response=self.accepted_response())
        paid_access.assert_called_once()
        self.assertEqual(paid_access.call_args.kwargs["company"], self.company)
        self.assertEqual(paid_access.call_args.kwargs["module"], self.balance.module)
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.consumed_documents, 0)
        self.assertFalse(DocumentUsageRecord.objects.exists())

    def test_inactive_subscription_is_rejected_even_when_paid_access_helper_is_stubbed_true(self):
        operation = self.make_operation()
        self.balance.subscription.status = Subscription.Status.INACTIVE
        self.balance.subscription.save(update_fields=["status"])
        with patch.object(Subscription, "has_paid_access_at", return_value=True, create=True):
            with self.assertRaises(ValidationError):
                record_verified_dian_usage(operation_id=operation.pk, dian_response=self.accepted_response())
        self.assertFalse(DocumentUsageRecord.objects.exists())

    def test_tenant_and_company_scope_is_enforced(self):
        other_tenant = Tenant.objects.create(name="Otra cuenta", nit="901000001")
        other_company = Company.objects.create(
            tenant=other_tenant, legal_name="Otra SAS", nit=other_tenant.nit,
            email="other@example.com", owner_first_name="Other", owner_last_name="User",
            country_id="CO", city_id="BOG", address="Calle 2", mobile="3001234568",
        )
        operation = self.make_operation(company=other_company)
        with patch.object(Subscription, "has_paid_access_at", return_value=True, create=True):
            with self.assertRaises(ValidationError):
                record_verified_dian_usage(operation_id=operation.pk, dian_response=self.accepted_response())
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.consumed_documents, 0)
        self.assertFalse(DocumentUsageRecord.objects.exists())

    def test_quota_overflow_rolls_back_record_and_counters_atomically(self):
        self.balance.quota = 0
        self.balance.committed_documents = 0
        self.balance.save(update_fields=["quota", "committed_documents"])
        operation = self.make_operation()
        with patch.object(Subscription, "has_paid_access_at", return_value=True, create=True):
            with self.assertRaises(ValidationError):
                record_verified_dian_usage(operation_id=operation.pk, dian_response=self.accepted_response())
        self.balance.refresh_from_db()
        self.pool.refresh_from_db()
        self.assertEqual(self.balance.consumed_documents, 0)
        self.assertEqual(self.pool.documents_consumed, 0)
        self.assertFalse(DocumentUsageRecord.objects.exists())

    def test_public_create_is_not_allowed_even_for_superadmin(self):
        user = get_user_model().objects.create_user(
            email="billing-admin@example.com", password="test-password",
            full_name="Billing Admin", admin_role="superadmin",
        )
        client = APIClient()
        client.force_authenticate(user=user)
        response = client.post(reverse("document-usage-list"), {
            "balance": self.balance.pk, "tenant": self.tenant.pk,
            "company": self.company.pk, "company_nit_snapshot": self.tenant.nit,
            "document_type": "invoice", "operation_identifier": "manual-post",
            "status": DocumentUsageRecord.Status.SUCCEEDED,
        }, format="json")
        self.assertEqual(response.status_code, 405)
        self.assertFalse(DocumentUsageRecord.objects.exists())

    def test_quota_snapshot_and_error_payload_reflect_exhausted_balance(self):
        from apps.billing.services import get_quota_snapshot, quota_error_payload

        self.balance.quota = 25
        self.balance.consumed_documents = 25
        self.balance.committed_documents = 0
        self.balance.save(update_fields=["quota", "consumed_documents", "committed_documents"])

        snapshot = get_quota_snapshot(self.company, document_type="Factura electrónica")
        self.assertEqual(snapshot["total_documents"], 25)
        self.assertEqual(snapshot["consumed_documents"], 25)
        self.assertEqual(snapshot["available_documents"], 0)
        self.assertEqual(snapshot["document_type"], "Factura electrónica")
        self.assertTrue(snapshot["has_active_quota"])

        payload = quota_error_payload(
            "El cupo de documentos está agotado.",
            code="quota_exhausted",
            company=self.company,
            document_type="Factura electrónica",
        )
        self.assertTrue(payload["quota_exhausted"])
        self.assertEqual(payload["code"], "quota_exhausted")
        self.assertEqual(payload["quota_info"]["total_documents"], 25)
        self.assertEqual(payload["quota_info"]["available_documents"], 0)


class WompiConfigTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_user(
            email="wompi-admin@example.com",
            password="test-password",
            full_name="Wompi Admin",
            admin_role="superadmin",
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)

    def test_wompi_config_defaults_encryption_prefix_validation_toggle_and_live_test(self):
        from unittest.mock import MagicMock

        # 1. Por defecto todos los 11 métodos aparecen desactivados
        res = self.client.get("/api/billing/wompi-config/")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(len(data["methods_catalog"]), 11)
        self.assertTrue(all(not m["enabled"] for m in data["methods_catalog"]))

        # 2. Rechaza llaves de producción en ambiente sandbox
        bad = self.client.put(
            "/api/billing/wompi-config/",
            {"environment": "sandbox", "public_key": "pub_prod_12345"},
            format="json",
        )
        self.assertEqual(bad.status_code, 400)

        # 3. Guarda llaves cifradas y devuelve enmascaradas (nunca en texto plano)
        save_res = self.client.put(
            "/api/billing/wompi-config/",
            {
                "environment": "sandbox",
                "is_enabled": True,
                "public_key": "pub_test_abc123456789",
                "private_key": "prv_test_secret_987654321",
                "events_secret": "test_events_evt_987654321",
                "integrity_secret": "test_integrity_int_987654321",
            },
            format="json",
        )
        self.assertEqual(save_res.status_code, 200)
        saved = save_res.json()
        self.assertTrue(saved["has_private_key"])
        self.assertIn("••••", saved["private_key_masked"])
        self.assertNotIn("987654321", saved["private_key_masked"])

        # 4. Toggle individual de un método
        tog = self.client.post("/api/billing/wompi-config/toggle-method/", {"method": "nequi", "enabled": True}, format="json")
        self.assertEqual(tog.status_code, 200)
        self.assertTrue(tog.json()["enabled_methods"]["nequi"])

        # 5. Probar conexión detecta métodos del plan Wompi en tiempo real
        fake_resp = MagicMock()
        fake_resp.read.return_value = (
            b'{"data":{"name":"Comercio Demo SAS","accepted_payment_methods":["CARD","PSE","NEQUI","DAVIPLATA"]}}'
        )
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False
        with patch("apps.billing.wompi_views.urllib.request.urlopen", return_value=fake_resp):
            test_res = self.client.post("/api/billing/wompi-config/test/", {"auto_enable_plan_methods": True}, format="json")
        self.assertEqual(test_res.status_code, 200)
        body = test_res.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["config"]["merchant_name"], "Comercio Demo SAS")
        self.assertTrue(body["config"]["enabled_methods"]["visa"])
        self.assertTrue(body["config"]["enabled_methods"]["pse"])
        self.assertTrue(body["config"]["enabled_methods"]["daviplata"])
