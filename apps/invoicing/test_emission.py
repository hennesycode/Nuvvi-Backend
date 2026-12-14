from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.inventory import stock_services
from apps.inventory.models import StockBalance, StockMovement
from apps.invoicing.emission import confirm_inventory, process_attempt, start_emission
from apps.invoicing.models import InvoiceEmissionAttempt, SalesInvoice, StockReservation
from apps.tenants.models import TenantUser

from .test_fiscal import (
    configure_connection,
    make_catalog,
    make_company,
    seed_resolution,
)


def accepted_response():
    return {
        "ok": True,
        "status_code": 200,
        "error_type": None,
        "data": {
            "uuid": "matias-ship-1",
            "XmlDocumentKey": "CUFE-ABC",
            "response": {
                "IsValid": "true",
                "StatusCode": "00",
                "StatusMessage": "La Factura Electrónica FEV1001, ha sido autorizada.",
            },
            "document_number": "FEV1001",
        },
    }


@override_settings(MATIAS_INVOICE_EMISSION_ENABLED=True)
class EmissionTests(TestCase):
    def setUp(self):
        configure_connection()
        from apps.companies.models import CompanyProviderLink

        self.user = User.objects.create_user(email="emit@test.local", password="x", full_name="Emit")
        self.company = make_company(owner=self.user)
        TenantUser.objects.create(tenant=self.company.tenant, user=self.user, role=TenantUser.Role.OWNER)
        CompanyProviderLink.objects.create(
            company=self.company,
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            environment="sandbox",
            matias_client_uuid="client-uuid-emit",
        )
        self.catalog = make_catalog(self.company)
        seed_resolution(self.company)
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.invoice = self._draft()
        response = self.client.post(
            f"/api/invoicing/invoices/{self.invoice.pk}/prepare/",
            {"resolution_id": "813"},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.pk),
        )
        assert response.data["prepared"], response.data
        self.preparation = self.invoice.preparations.get(status="prepared")

    def _draft(self, quantity="2"):
        response = self.client.post(
            "/api/invoicing/invoices/",
            {
                "customer": {
                    "company_name": "Cliente SAS",
                    "dni": "900123456",
                    "email": "cliente@example.com",
                    "identity_document_id": "3",
                    "country_id": "45",
                    "city_id": "149",
                    "postal_code": "110111",
                },
                "warehouse_id": self.catalog["warehouse"].id,
                "location_id": self.catalog["location"].id,
                "lines": [{"variant_id": self.catalog["variant"].id, "quantity": quantity}],
                "payments": [{"payment_method_id": 1, "means_payment_id": 10, "value_paid": "119000.00"}],
            },
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.pk),
        )
        assert response.status_code == 201, response.data
        return SalesInvoice.objects.get(pk=response.data["id"])

    def _run(self, response, quantity="2"):
        with patch("apps.invoicing.emission.reserve_resources", side_effect=lambda invoice: invoice), patch(
            "apps.invoicing.emission._consume_quota", return_value=None
        ), patch("apps.invoicing.emission.matias_request", return_value=response):
            attempt = start_emission(self.invoice, self.preparation, actor=self.user)
            attempt = process_attempt(attempt.pk, actor=self.user)
        self.invoice.refresh_from_db()
        return attempt

    def test_acceptance_confirms_invoice_and_stock_once(self):
        attempt = self._run(accepted_response())
        self.assertEqual(attempt.status, InvoiceEmissionAttempt.STATUS_VALIDATED)
        self.assertEqual(self.invoice.status, SalesInvoice.STATUS_VALIDATED)
        self.assertEqual(self.invoice.fiscal_number, "FEV1001")
        self.assertEqual(self.invoice.cufe, "CUFE-ABC")
        self.assertEqual(self.invoice.inventory_state, "confirmed")
        balance = StockBalance.objects.get(variant=self.catalog["variant"], location=self.catalog["location"])
        self.assertEqual(balance.quantity, Decimal("8.000"))
        self.assertEqual(StockMovement.objects.filter(company=self.company, movement_type=StockMovement.OUT).count(), 1)
        confirm_inventory(self.invoice)
        self.assertEqual(StockBalance.objects.get(variant=self.catalog["variant"], location=self.catalog["location"]).quantity, Decimal("8.000"))
        self.assertEqual(StockMovement.objects.filter(company=self.company, movement_type=StockMovement.OUT).count(), 1)

    def test_rejection_releases_and_keeps_stock(self):
        response = {
            "ok": True,
            "status_code": 200,
            "error_type": None,
            "data": {
                "response": {
                    "IsValid": "false",
                    "StatusCode": "99",
                    "StatusMessage": "Documento con errores en campos obligatorios.",
                }
            },
        }
        attempt = self._run(response)
        self.assertEqual(attempt.status, InvoiceEmissionAttempt.STATUS_REJECTED)
        self.assertEqual(self.invoice.status, SalesInvoice.STATUS_REJECTED)
        self.assertIn("errores", self.invoice.rejection_reason.lower())
        balance = StockBalance.objects.get(variant=self.catalog["variant"], location=self.catalog["location"])
        self.assertEqual(balance.quantity, Decimal("10.000"))

    def test_http_200_without_acceptance_is_uncertain(self):
        response = {"ok": True, "status_code": 200, "error_type": None, "data": {"success": True, "message": "Solicitud procesada"}}
        attempt = self._run(response)
        self.assertEqual(attempt.status, InvoiceEmissionAttempt.STATUS_UNCERTAIN)
        self.assertEqual(self.invoice.status, SalesInvoice.STATUS_UNCERTAIN)
        self.assertEqual(StockBalance.objects.get(variant=self.catalog["variant"], location=self.catalog["location"]).quantity, Decimal("10.000"))

    def test_timeout_is_uncertain(self):
        response = {"ok": False, "status_code": 0, "error_type": "TIMEOUT", "data": {}, "error": "timeout"}
        attempt = self._run(response)
        self.assertEqual(attempt.status, InvoiceEmissionAttempt.STATUS_UNCERTAIN)

    def test_reservations_block_manual_outbound(self):
        StockReservation.objects.create(
            company=self.company,
            invoice=self.invoice,
            variant=self.catalog["variant"],
            location=self.catalog["location"],
            quantity=Decimal("8.000"),
            status=StockReservation.STATUS_ACTIVE,
        )
        movement = stock_services.create_draft(
            company=self.company,
            actor=self.user,
            data={
                "movement_type": StockMovement.OUT,
                "reason": "Salida manual",
                "reference": "QA",
                "idempotency_key": "00000000-0000-4000-8000-000000000001",
                "lines": [{"variant": self.catalog["variant"].id, "location": self.catalog["location"].id, "quantity": Decimal("5.000")}],
            },
        )
        with self.assertRaises(Exception):
            stock_services.confirm(
                company=self.company,
                tenant=self.company.tenant,
                movement_id=movement.pk,
                actor=self.user,
                audit=lambda _m: None,
            )
        self.assertEqual(StockBalance.objects.get(variant=self.catalog["variant"], location=self.catalog["location"]).quantity, Decimal("10.000"))

from apps.billing.models import SubscriptionModuleBalance
from apps.invoicing.emission import EmissionError, _consume_quota, release_resources, reserve_resources
from apps.plans.models import Plan
from apps.subscriptions.models import Subscription


class QuotaReservationTests(TestCase):
    def setUp(self):
        configure_connection()
        from apps.companies.models import CompanyProviderLink

        self.user = User.objects.create_user(email="quota@test.local", password="x", full_name="Quota")
        self.company = make_company(owner=self.user)
        TenantUser.objects.create(tenant=self.company.tenant, user=self.user, role=TenantUser.Role.OWNER)
        CompanyProviderLink.objects.create(
            company=self.company,
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            environment="sandbox",
            matias_client_uuid="client-uuid-quota",
        )
        self.catalog = make_catalog(self.company)
        plan = Plan.objects.create(code="QA-QUOTA", name="QA Quota")
        from django.utils import timezone as tz
        from datetime import timedelta

        self.subscription = Subscription.objects.create(
            tenant=self.company.tenant,
            plan=plan,
            status=Subscription.Status.ACTIVE,
            current_period_start=tz.now() - timedelta(days=1),
            current_period_end=tz.now() + timedelta(days=30),
        )
        self.balance = SubscriptionModuleBalance.objects.create(
            subscription=self.subscription,
            tenant=self.company.tenant,
            company=self.company,
            company_nit_snapshot=self.company.nit,
            module=SubscriptionModuleBalance.Module.INVOICING,
            quota=1,
            committed_documents=0,
            consumed_documents=0,
            period_starts_at=tz.now() - timedelta(days=1),
            period_ends_at=tz.now() + timedelta(days=30),
            status=SubscriptionModuleBalance.Status.ACTIVE,
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.invoice_a = self._draft("A")
        self.invoice_b = self._draft("B")

    def _draft(self, suffix):
        response = self.client.post(
            "/api/invoicing/invoices/",
            {
                "customer": {
                    "company_name": f"Cliente {suffix}",
                    "dni": f"90000000{suffix}",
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
        return SalesInvoice.objects.get(pk=response.data["id"])

    def test_quota_is_reserved_released_and_consumed_once(self):
        reserve_resources(self.invoice_a)
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.committed_documents, 1)
        reserve_resources(self.invoice_a)
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.committed_documents, 1)
        with self.assertRaises(EmissionError):
            reserve_resources(self.invoice_b)
        release_resources(self.invoice_a)
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.committed_documents, 0)
        reserve_resources(self.invoice_b)
        _consume_quota(self.invoice_b)
        self.balance.refresh_from_db()
        self.invoice_b.refresh_from_db()
        self.assertEqual(self.balance.committed_documents, 0)
        self.assertEqual(self.balance.consumed_documents, 1)
        self.assertEqual(self.invoice_b.quota_state, "consumed")
        _consume_quota(self.invoice_b)
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.consumed_documents, 1)

    def test_active_subscription_auto_creates_module_balance_for_invoicing(self):
        SubscriptionModuleBalance.objects.all().delete()
        self.subscription.matias_assigned_documents = 10
        self.subscription.save(update_fields=["matias_assigned_documents"])
        reserve_resources(self.invoice_a)
        created = SubscriptionModuleBalance.objects.get(company=self.company, subscription=self.subscription)
        self.assertEqual(created.quota, 10)
        self.assertEqual(created.committed_documents, 1)

    def test_admin_can_delete_unused_subscription(self):
        admin = User.objects.create_superuser(email="admin@quota.local", password="x", full_name="Admin")
        admin_client = APIClient()
        admin_client.force_authenticate(admin)
        resp = admin_client.delete(f"/api/subscriptions/{self.subscription.pk}/")
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(Subscription.objects.filter(pk=self.subscription.pk).exists())


@override_settings(MATIAS_INVOICE_EMISSION_ENABLED=True)
class EmissionConcurrencyTests(TestCase):
    """Idempotencia del flujo HTTP: emitir dos veces no duplica documento ni inventario."""

    def setUp(self):
        configure_connection()
        from apps.companies.models import CompanyProviderLink

        self.user = User.objects.create_user(email="conc@test.local", password="x", full_name="Conc")
        self.company = make_company(owner=self.user)
        TenantUser.objects.create(tenant=self.company.tenant, user=self.user, role=TenantUser.Role.OWNER)
        CompanyProviderLink.objects.create(
            company=self.company,
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            environment="sandbox",
            matias_client_uuid="client-uuid-conc",
        )
        self.catalog = make_catalog(self.company)
        seed_resolution(self.company)
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.invoice = self._draft()
        response = self.client.post(
            f"/api/invoicing/invoices/{self.invoice.pk}/prepare/",
            {"resolution_id": "813"},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.pk),
        )
        assert response.data["prepared"], response.data
        self.preparation = self.invoice.preparations.get(status="prepared")

    def _draft(self, quantity="2"):
        response = self.client.post(
            "/api/invoicing/invoices/",
            {
                "customer": {
                    "company_name": "Cliente Concurrencia",
                    "dni": "900555666",
                    "email": "conc@example.com",
                    "identity_document_id": "3",
                    "country_id": "45",
                    "city_id": "149",
                    "postal_code": "110111",
                },
                "warehouse_id": self.catalog["warehouse"].id,
                "location_id": self.catalog["location"].id,
                "lines": [{"variant_id": self.catalog["variant"].id, "quantity": quantity}],
            },
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.pk),
        )
        assert response.status_code == 201, response.data
        return SalesInvoice.objects.get(pk=response.data["id"])

    def test_duplicate_issue_request_reuses_single_attempt(self):
        with patch("apps.invoicing.emission.reserve_resources", side_effect=lambda invoice: invoice):
            first = start_emission(self.invoice, self.preparation, actor=self.user)
            second = start_emission(self.invoice, self.preparation, actor=self.user)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(InvoiceEmissionAttempt.objects.filter(invoice=self.invoice).count(), 1)

    def test_double_processing_transmits_once_and_confirms_stock_once(self):
        with patch("apps.invoicing.emission.reserve_resources", side_effect=lambda invoice: invoice), patch(
            "apps.invoicing.emission._consume_quota", return_value=None
        ), patch("apps.invoicing.emission.matias_request", return_value=accepted_response()) as provider:
            attempt = start_emission(self.invoice, self.preparation, actor=self.user)
            first = process_attempt(attempt.pk, actor=self.user)
            second = process_attempt(attempt.pk, actor=self.user)
        self.assertEqual(provider.call_count, 1)
        self.assertEqual(first.status, InvoiceEmissionAttempt.STATUS_VALIDATED)
        self.assertEqual(second.status, InvoiceEmissionAttempt.STATUS_VALIDATED)
        self.assertEqual(
            StockMovement.objects.filter(company=self.company, movement_type=StockMovement.OUT).count(), 1
        )
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, SalesInvoice.STATUS_VALIDATED)
        self.assertEqual(self.invoice.inventory_state, "confirmed")

    def test_second_worker_cannot_claim_sending_attempt(self):
        with patch("apps.invoicing.emission.reserve_resources", side_effect=lambda invoice: invoice), patch(
            "apps.invoicing.emission.matias_request"
        ) as provider:
            attempt = start_emission(self.invoice, self.preparation, actor=self.user)
            InvoiceEmissionAttempt.objects.filter(pk=attempt.pk).update(
                status=InvoiceEmissionAttempt.STATUS_SENDING
            )
            result = process_attempt(attempt.pk, actor=self.user)
        provider.assert_not_called()
        self.assertEqual(result.status, InvoiceEmissionAttempt.STATUS_SENDING)

    def test_uncertain_invoice_is_not_reissued_automatically(self):
        uncertain = {"ok": True, "status_code": 200, "error_type": None, "data": {"success": True, "message": "Procesando"}}
        with patch("apps.invoicing.emission.reserve_resources", side_effect=lambda invoice: invoice), patch(
            "apps.invoicing.emission._consume_quota", return_value=None
        ), patch("apps.invoicing.emission.matias_request", return_value=uncertain):
            attempt = start_emission(self.invoice, self.preparation, actor=self.user)
            process_attempt(attempt.pk, actor=self.user)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, SalesInvoice.STATUS_UNCERTAIN)
        with patch("apps.invoicing.emission.reserve_resources", side_effect=lambda invoice: invoice):
            with self.assertRaises(EmissionError):
                start_emission(self.invoice, self.preparation, actor=self.user)

