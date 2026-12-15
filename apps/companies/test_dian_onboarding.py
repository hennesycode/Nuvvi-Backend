"""Pruebas focalizadas de Habilitación DIAN, software, certificados, run-test y gate comercial."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.billing.models import DigitalCertificateRecord, SubscriptionModuleBalance
from apps.companies.dian_onboarding import evaluate_company_readiness
from apps.companies.models import Company, CompanyDianProfile, CompanyProviderLink, DianHabilitationAttempt
from apps.dian.matias_service import encrypt_secret
from apps.dian.models import MatiasCatalogSync, MatiasConnection
from apps.invoicing.emission import emission_enabled_for
from apps.invoicing.models import NumberingRangeSnapshot
from apps.plans.models import Plan
from apps.subscriptions.models import Subscription
from apps.tenants.models import Tenant, TenantUser


class DianOnboardingTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.owner = User.objects.create_user(email="owner@dian.test", password="Pass1234!", first_name="Owner")
        self.admin = User.objects.create_superuser(email="super@dian.test", password="Pass1234!", first_name="Admin")
        self.other_user = User.objects.create_user(email="other@dian.test", password="Pass1234!", first_name="Other")
        self.tenant = Tenant.objects.create(name="Tenant DIAN")
        self.company = Company.objects.create(
            tenant=self.tenant,
            owner_user=self.owner,
            legal_name="COMERCIALIZADORA DIAN S.A.S.",
            nit="900888777",
            verification_digit="4",
            email="facturacion@dian.test",
            address="Cra 10 # 20-30",
            organization_type_id=1,
            fiscal_regime_id=1,
            accounting_regime_id=48,
            city_id=149,
            environment="production",
            local_status=Company.LOCAL_ACTIVE,
        )
        TenantUser.objects.create(tenant=self.tenant, user=self.owner, role="owner")
        self.plan = Plan.objects.create(code="PRO-DIAN", name="Plan Pro", monthly_price=50000, is_active=True)
        now = timezone.now()
        self.sub = Subscription.objects.create(
            tenant=self.tenant,
            plan=self.plan,
            status="active",
            current_period_start=now,
            current_period_end=now + timedelta(days=30),
        )
        SubscriptionModuleBalance.objects.create(
            company=self.company,
            tenant=self.tenant,
            subscription=self.sub,
            company_nit_snapshot=self.company.nit,
            module=SubscriptionModuleBalance.Module.INVOICING,
            quota=100,
            consumed_documents=0,
            committed_documents=0,
            period_starts_at=now,
            period_ends_at=now + timedelta(days=30),
            status=SubscriptionModuleBalance.Status.ACTIVE,
        )
        self.conn = MatiasConnection.objects.create(
            environment="production",
            enabled=True,
            base_url="https://api-v2.matias-api.com/api/ubl2.1",
            encrypted_access_token=encrypt_secret("prod-token-mock"),
            token_expires_at=timezone.now() + timedelta(days=30),
        )
        self.link = CompanyProviderLink.objects.create(
            company=self.company,
            environment="production",
            provider="MATIAS",
            matias_client_uuid="11111111-2222-3333-4444-555555555555",
            provider_status=CompanyProviderLink.STATUS_REGISTERED,
            enabled_in_provider=True,
        )
        MatiasCatalogSync.objects.create(
            connection=self.conn,
            catalog_name="type_documents",
            endpoint="/type-documents",
            catalog_data=[{"id": 7, "code": "01"}],
        )

    def test_incomplete_company_and_production_gate_fail_closed(self):
        self.company.address = ""
        self.company.save(update_fields=["address"])
        readiness = evaluate_company_readiness(self.company)
        self.assertFalse(readiness["production_ready"])
        self.assertIn("Dirección", readiness["missing_fields"])

    def test_expired_certificate_blocks_run_test(self):
        DigitalCertificateRecord.objects.create(
            tenant=self.tenant,
            company=self.company,
            nit_snapshot=self.company.nit,
            issuer="Test CA",
            is_current=True,
            status=DigitalCertificateRecord.Status.EXPIRED,
            expires_at=timezone.now() - timedelta(days=5),
        )
        CompanyDianProfile.objects.create(
            company=self.company,
            software_id="27",
            software_identification="sw-uuid-123",
            testset_id="ts-123",
            certificate_status=CompanyDianProfile.CERT_EXPIRED,
            certificate_expires_at=timezone.now() - timedelta(days=5),
        )
        self.client.force_authenticate(self.owner)
        res = self.client.post(
            "/api/portal/dian-onboarding/run-test/",
            {"confirm": True},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.pk),
        )
        self.assertEqual(res.status_code, 400)

    @patch("apps.companies.dian_onboarding.matias_request")
    def test_software_save_run_test_polling_and_commercial_authorization(self, matias_mock):
        DigitalCertificateRecord.objects.create(
            tenant=self.tenant,
            company=self.company,
            nit_snapshot=self.company.nit,
            issuer="Test CA",
            is_current=True,
            status=DigitalCertificateRecord.Status.VALID,
            expires_at=timezone.now() + timedelta(days=180),
        )
        NumberingRangeSnapshot.objects.create(
            company=self.company,
            environment="production",
            kind="resolutions",
            success=True,
            payload={
                "resolutions": [
                    {
                        "type_document_id": 7,
                        "resolution_number": "18764000001",
                        "prefix": "FE",
                        "active": True,
                        "date_up": (timezone.localdate() + timedelta(days=365)).isoformat(),
                    }
                ]
            },
        )
        self.client.force_authenticate(self.owner)

        # 1. Save software DIAN
        matias_mock.return_value = {"ok": True, "status_code": 200, "data": {"id": 27}}
        sw = self.client.post(
            "/api/portal/dian-onboarding/software/",
            {"identification": "sw-uuid-999", "pin": "12345", "testsetid": "ts-uuid-999", "environment_id": 2},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.pk),
        )
        self.assertEqual(sw.status_code, 200)
        self.assertEqual(sw.data["profile"]["software_id"], "27")
        self.assertNotIn("pin", sw.data["profile"])

        # 2. Start run-test
        matias_mock.return_value = {"ok": True, "status_code": 200, "data": {"process_id": "proc-77"}}
        run_res = self.client.post(
            "/api/portal/dian-onboarding/run-test/",
            {"confirm": True},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.pk),
        )
        self.assertEqual(run_res.status_code, 202)
        self.assertEqual(run_res.data["profile"]["onboarding_stage"], "testing")

        # 3. Duplicate run-test while testing -> 409
        dup_res = self.client.post(
            "/api/portal/dian-onboarding/run-test/",
            {"confirm": True},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.pk),
        )
        self.assertEqual(dup_res.status_code, 409)

        # 4. Poll finished -> habilitated, still NOT production_ready until admin authorizes!
        matias_mock.side_effect = [
            {"ok": True, "status_code": 200, "data": {"status": "FINISHED", "accepted_documents": 10, "rejected_documents": 0}},
            {"ok": True, "status_code": 200, "data": {"id": 27, "environment_id": 1}},
        ]
        poll_res = self.client.get("/api/portal/dian-onboarding/test-status/", HTTP_X_COMPANY_ID=str(self.company.pk))
        self.assertEqual(poll_res.status_code, 200)
        self.assertEqual(poll_res.data["profile"]["onboarding_stage"], "habilitated")
        self.assertTrue(poll_res.data["technical_ready"])
        self.assertFalse(poll_res.data["production_ready"])

        # 5. Non-admin cannot authorize production
        forb = self.client.post(f"/api/admin/companies/{self.company.pk}/dian-authorize/", {"authorize": True}, format="json")
        self.assertEqual(forb.status_code, 403)

        # 6. SuperAdmin authorizes production -> production_ready=True and emission_enabled_for=True
        self.client.force_authenticate(self.admin)
        auth = self.client.post(f"/api/admin/companies/{self.company.pk}/dian-authorize/", {"authorize": True}, format="json")
        self.assertEqual(auth.status_code, 200)
        self.assertTrue(auth.data["production_ready"])

        # 7. Cross-tenant access blocked
        self.client.force_authenticate(self.other_user)
        cross = self.client.get("/api/portal/dian-onboarding/", HTTP_X_COMPANY_ID=str(self.company.pk))
        self.assertEqual(cross.status_code, 403)
