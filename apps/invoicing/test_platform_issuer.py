from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from apps.billing.models import CheckoutOrder
from apps.companies.models import Company
from apps.companies.services import CompanyApplicationService, CompanyValidationError
from apps.dian.models import MatiasConnection
from apps.dian.matias_service import encrypt_secret
from apps.invoicing.emission import _connection, confirm_inventory, reserve_resources
from apps.invoicing.fiscal import fetch_resolutions
from apps.invoicing.models import SalesInvoice
from apps.invoicing.platform_issuer import (
    create_subscription_invoice_for_order,
    get_or_init_platform_issuer,
    sync_platform_issuer_from_matias,
)

User = get_user_model()


class PlatformIssuerTests(APITestCase):
    def setUp(self):
        self.superadmin = User.objects.create_superuser(
            email="super@nuvvi.cloud",
            password="SafePassword123!",
            full_name="Admin Principal",
        )
        self.staff_user = User.objects.create_user(
            email="staff@nuvvi.cloud",
            password="SafePassword123!",
            full_name="Staff User",
            is_staff=True,
            admin_role=User.ROLE_SUPPORT,
        )
        self.conn = MatiasConnection.objects.create(
            name="Sandbox Casa de Software",
            environment="sandbox",
            base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
            enabled=True,
            encrypted_access_token=encrypt_secret("tok_sandbox_test"),
            parent_company_uuid="parent-uuid-001",
        )

    def test_platform_issuer_defaults_and_excluded_from_clients_list(self):
        company, created = get_or_init_platform_issuer("sandbox", actor=self.superadmin)
        self.assertTrue(created)
        self.assertTrue(company.is_platform_issuer)
        self.assertEqual(company.nit, "1006116883")
        self.assertIn("Maria Paula", company.legal_name)

        self.client.force_authenticate(user=self.superadmin)
        res = self.client.get("/api/admin/companies/", {"environment": "sandbox"})
        self.assertEqual(res.status_code, 200)
        rows = res.data["results"] if isinstance(res.data, dict) and "results" in res.data else res.data
        self.assertFalse(any(str(r.get("id")) == str(company.id) for r in rows))

    def test_cannot_register_casa_de_software_nit_as_customer_subaccount(self):
        get_or_init_platform_issuer("sandbox", actor=self.superadmin)
        service = CompanyApplicationService(environment="sandbox", user=self.superadmin)
        with self.assertRaises(CompanyValidationError):
            service.create_local_company(
                data={"nit": "1006116883", "email": "maria@test.co"},
                request_id="self-sub-req-1",
            )

    @patch("apps.invoicing.platform_issuer.matias_request")
    def test_sync_platform_issuer_calls_get_company_without_client_uuid(self, mock_req):
        mock_req.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {
                "data": {
                    "company_name": "MARIA PAULA RAMIREZ ORTEGON",
                    "dni": "1006116883",
                    "dv": "4",
                    "email": "mp@nuvvi.cloud",
                    "address": "Carrera 6 33 33",
                    "mobile": "3100000000",
                    "country_id": "45",
                    "department_id": "16",
                    "city_id": "50001",
                    "identity_document": {"id": 1, "code": "13", "name": "Cédula de ciudadanía"},
                    "type_organization": {"id": 2, "code": "2", "name": "Persona natural"},
                    "tax_regime": {"id": 2, "code": "49", "name": "No responsable de IVA"},
                }
            },
        }
        result = sync_platform_issuer_from_matias("sandbox", actor=self.superadmin)
        self.assertTrue(result["synced"])
        called_endpoint = mock_req.call_args.args[1]
        self.assertEqual(called_endpoint, "/company")
        self.assertNotIn("client_uuid", called_endpoint)

        company = Company.objects.get(is_platform_issuer=True, environment="sandbox")
        self.assertEqual(company.accounting_regime_code, "49")
        self.assertEqual(company.city_id, "50001")
        self.assertEqual(company.country_id, "45")
        self.assertFalse(result["company"]["is_iva_responsible"])

    @patch("apps.dian.matias_service.matias_request")
    def test_connection_and_resolutions_omit_client_uuid_for_platform_issuer(self, mock_req):
        company, _ = get_or_init_platform_issuer("sandbox", actor=self.superadmin)
        conn, link = _connection(company)
        self.assertEqual(conn.pk, self.conn.pk)
        self.assertIsNone(link)

        mock_req.return_value = {"ok": True, "status_code": 200, "data": {"dataRecords": {"data": []}}}
        fetch_resolutions(company, sync=False)
        called_endpoints = [call.args[1] for call in mock_req.call_args_list]
        self.assertTrue(any("/resolutions" in ep for ep in called_endpoints))
        self.assertTrue(any("/numbering-range" in ep for ep in called_endpoints))
        for ep in called_endpoints:
            self.assertNotIn("client_uuid", ep)

    def test_service_invoice_api_permissions_unlimited_quota_and_no_inventory(self):
        # Non-superadmin blocked
        self.client.force_authenticate(user=self.staff_user)
        forbidden = self.client.get("/api/invoicing/platform/issuer/")
        self.assertEqual(forbidden.status_code, 403)

        # Superadmin creates service invoice without inventory
        self.client.force_authenticate(user=self.superadmin)
        res = self.client.post(
            "/api/invoicing/platform/service-invoices/",
            {
                "environment": "sandbox",
                "customer": {
                    "company_name": "Cliente Demo SAS",
                    "dni": "901.234.567",
                    "email": "cliente@demo.co",
                    "identity_document_code": "NIT",
                    "type_organization_id": 1,
                },
                "lines": [
                    {
                        "name": "Suscripción NUVVI Negocio",
                        "quantity": "1",
                        "unit_price": "39900.00",
                        "tax_rate": "0.00",
                    }
                ],
                "payment_terms": "cash",
                "means_payment_id": 47,
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        invoice = SalesInvoice.objects.get(pk=res.data["id"])
        self.assertEqual(invoice.total, Decimal("39900.00"))
        self.assertEqual(invoice.customer_dni, "901234567")
        self.assertEqual(invoice.quota_state, "platform_unlimited")
        self.assertEqual(invoice.inventory_state, "skipped")

        # reserve_resources & confirm_inventory skip stock and local quota limit
        reserved = reserve_resources(invoice)
        self.assertEqual(reserved.quota_state, "platform_unlimited")
        self.assertEqual(reserved.inventory_state, "skipped")
        confirmed = confirm_inventory(reserved, actor=self.superadmin)
        self.assertEqual(confirmed.inventory_state, "skipped")

    @override_settings(MATIAS_INVOICE_EMISSION_ENABLED=False, MATIAS_SANDBOX_EMISSION_ENABLED=False)
    def test_auto_subscription_invoice_on_wompi_order_is_idempotent_and_safe(self):
        company, _ = get_or_init_platform_issuer("sandbox", actor=self.superadmin)
        company.accounting_regime_code = "49"
        company.accounting_regime_name = "No responsable de IVA"
        company.save(update_fields=["accounting_regime_code", "accounting_regime_name"])

        order = CheckoutOrder.objects.create(
            reference="NVV-INV-TEST-1",
            environment="sandbox",
            offer_kind="plan",
            offer_id=1,
            offer_name="NUVVI Negocio",
            billing_cycle="monthly",
            currency="COP",
            amount_in_cents=3990000,
            selected_method_key="nequi",
            status=CheckoutOrder.Status.APPROVED,
            billing_data={
                "person_type": "juridica",
                "document_type": "NIT",
                "document_number": "900111222",
                "verification_digit": "3",
                "legal_name": "Comprador Test SAS",
                "email": "compras@test.co",
                "phone": "3001234567",
                "address": "Calle 1 # 2-3",
            },
        )
        inv1 = create_subscription_invoice_for_order(order, auto_emit=True)
        inv2 = create_subscription_invoice_for_order(order, auto_emit=True)
        self.assertIsNotNone(inv1)
        self.assertEqual(inv1.id, inv2.id)
        self.assertEqual(inv1.status, SalesInvoice.STATUS_DRAFT)  # fail-closed when emission flag off
        self.assertEqual(inv1.tax_total, Decimal("0.00"))  # never invents IVA 19% for regime 49
        self.assertEqual(inv1.total, Decimal("39900.00"))
        self.assertTrue(inv1.customer_snapshot["skip_inventory_deduction"])

    def test_invoice_catalog_returns_clients_plans_and_bundles_for_superadmin_only(self):
        from apps.plans.models import Plan, PlanBundle

        billing_plan = Plan.objects.create(
            code="cat-negocio",
            name="NUVVI Negocio",
            plan_type="invoicing",
            monthly_price=Decimal("39900.00"),
            yearly_price=Decimal("359000.00"),
            is_active=True,
        )
        payroll_plan = Plan.objects.create(
            code="cat-nomina",
            name="Nómina Inicial",
            plan_type="payroll",
            monthly_price=Decimal("9900.00"),
            yearly_price=Decimal("99000.00"),
            is_active=True,
        )
        PlanBundle.objects.create(
            slug="cat-combo",
            name="Comercial",
            billing_plan=billing_plan,
            payroll_plan=payroll_plan,
            discount_percent=5,
            is_active=True,
        )
        Company.objects.create(
            environment="sandbox",
            legal_name="Cliente Real SAS",
            nit="900777888",
            email="real@cliente.co",
            owner_first_name="Ana",
            owner_last_name="Diaz",
            country_id="45",
            city_id="149",
            address="Calle 1",
            mobile="3001234567",
        )

        # Non-superadmin blocked
        self.client.force_authenticate(user=self.staff_user)
        forbidden = self.client.get("/api/invoicing/platform/invoice-catalog/")
        self.assertEqual(forbidden.status_code, 403)

        # Superadmin gets clients + plans + bundles
        self.client.force_authenticate(user=self.superadmin)
        res = self.client.get("/api/invoicing/platform/invoice-catalog/", {"environment": "sandbox"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(any(c["company_name"] == "Cliente Real SAS" for c in res.data["clients"]))
        self.assertTrue(any(p["name"] == "NUVVI Negocio" for p in res.data["plans"]))
        self.assertTrue(any(b["name"] == "Comercial" for b in res.data["bundles"]))

    @override_settings(MATIAS_INVOICE_EMISSION_ENABLED=False, MATIAS_SANDBOX_EMISSION_ENABLED=False)
    def test_wompi_order_and_service_invoice_skip_when_subscription_disables_electronic_invoice(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.plans.models import Plan
        from apps.subscriptions.models import Subscription
        from apps.tenants.models import Tenant

        tenant = Tenant.objects.create(name="Sin FE SAS", nit="900555666", email="sinfe@demo.co")
        plan = Plan.objects.create(code="sin-fe", name="Plan Sin FE", monthly_price=Decimal("39900.00"), is_active=True)
        now = timezone.now()
        sub = Subscription.objects.create(
            tenant=tenant,
            plan=plan,
            status=Subscription.Status.ACTIVE,
            billing_cycle=Subscription.BillingCycle.MONTHLY,
            current_period_start=now,
            current_period_end=now + timedelta(days=30),
            requires_electronic_invoice=False,
        )
        order = CheckoutOrder.objects.create(
            reference="NVV-NOFE-TEST-1",
            environment="sandbox",
            offer_kind="plan",
            offer_id=plan.pk,
            offer_name="Plan Sin FE",
            billing_cycle="monthly",
            currency="COP",
            amount_in_cents=3990000,
            selected_method_key="nequi",
            status=CheckoutOrder.Status.APPROVED,
            provisioned_subscription=sub,
            billing_data={
                "person_type": "juridica",
                "document_type": "NIT",
                "document_number": "900555666",
                "legal_name": "Sin FE SAS",
                "email": "sinfe@demo.co",
            },
        )
        self.assertIsNone(create_subscription_invoice_for_order(order, auto_emit=True))
        self.assertFalse(SalesInvoice.objects.filter(customer_snapshot__checkout_order_reference="NVV-NOFE-TEST-1").exists())

        self.client.force_authenticate(user=self.superadmin)
        blocked_res = self.client.post(
            "/api/invoicing/platform/service-invoices/",
            {
                "environment": "sandbox",
                "subscription_id": sub.pk,
                "customer": {"company_name": "Sin FE SAS", "dni": "900555666", "email": "sinfe@demo.co"},
                "lines": [{"name": "Suscripción", "quantity": "1", "unit_price": "39900.00"}],
            },
            format="json",
        )
        self.assertEqual(blocked_res.status_code, 400)
