import hashlib
import json

from django.test import override_settings
from rest_framework.test import APITestCase

from apps.leads.models import Lead
from apps.plans.models import Plan

from .models import CheckoutOrder, WompiGatewayConfig
from .wompi_checkout import compute_wompi_integrity_signature, verify_wompi_event_checksum


class WompiCheckoutTests(APITestCase):
    def setUp(self):
        self.plan = Plan.objects.create(
            code="test-negocio",
            name="NUVVI Negocio",
            plan_type="invoicing",
            catalog_status=Plan.CatalogStatus.PUBLISHED,
            visibility=Plan.Visibility.PUBLIC,
            monthly_price="39900.00",
            yearly_price="359000.00",
            max_documents_per_month=50,
            is_active=True,
        )
        self.cfg = WompiGatewayConfig.objects.create(
            singleton_key="wompi",
            environment=WompiGatewayConfig.Environment.SANDBOX,
            is_enabled=True,
            public_key="pub_test_demo123456",
            enabled_methods={"nequi": True, "pse": True, "visa": False},
        )

    def test_public_methods_only_exposes_enabled_methods_and_no_secrets(self):
        res = self.client.get("/api/public/checkout/wompi-methods/")
        self.assertEqual(res.status_code, 200)
        keys = [m["key"] for m in res.data["methods"]]
        self.assertEqual(set(keys), {"nequi", "pse"})
        self.assertNotIn("private_key", res.data)
        self.assertNotIn("integrity_secret", res.data)
        self.assertNotIn("events_secret", res.data)

        # Disabling PSE immediately removes it from public checkout
        self.cfg.enabled_methods = {"nequi": True, "pse": False}
        self.cfg.save(update_fields=["enabled_methods"])
        res2 = self.client.get("/api/public/checkout/wompi-methods/")
        keys2 = [m["key"] for m in res2.data["methods"]]
        self.assertEqual(keys2, ["nequi"])

    def test_order_creation_uses_server_price_and_rejects_disabled_method(self):
        lead = Lead.objects.create(
            source="comenzar",
            first_name="Laura",
            last_name="Gómez",
            email="laura@empresa.co",
            phone="+573001234567",
            funnel_stage=Lead.FunnelStage.STEP_3,
        )
        billing = {
            "person_type": "juridica",
            "document_type": "NIT",
            "document_number": "800.197.268",
            "legal_name": "Comercializadora Nuvvi S.A.S.",
            "email": "facturas@nuvvi.co",
            "phone": "3001234567",
            "department": "Antioquia",
            "city": "Medellín",
            "address": "Cra 43A # 1-50",
            "tax_regime": "responsable_iva",
        }

        # Disabled method rejected
        bad = self.client.post(
            "/api/public/checkout/orders/",
            {
                "offer_kind": "plan",
                "offer_id": self.plan.id,
                "billing_cycle": "monthly",
                "payment_method_key": "visa",
                "billing_data": billing,
            },
            format="json",
        )
        self.assertEqual(bad.status_code, 400)

        # Valid order ignores any tampered client amount
        res = self.client.post(
            "/api/public/checkout/orders/",
            {
                "offer_kind": "plan",
                "offer_id": self.plan.id,
                "billing_cycle": "monthly",
                "amount_in_cents": 100,  # tampered!
                "payment_method_key": "nequi",
                "session_token": str(lead.session_token),
                "billing_data": billing,
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.data["order"]["amount_in_cents"], 3990000)
        order = CheckoutOrder.objects.get(reference=res.data["order"]["reference"])
        self.assertEqual(order.billing_data["document_number"], "800197268")
        self.assertEqual(order.billing_data["verification_digit"], "4")
        lead.refresh_from_db()
        self.assertEqual(lead.funnel_stage, Lead.FunnelStage.PENDING_PAYMENT)

    def test_integrity_signature_and_webhook_checksum(self):
        sig = compute_wompi_integrity_signature("REF-1", 3990000, "COP", "test_integrity_xyz")
        expected = hashlib.sha256(b"REF-13990000COPtest_integrity_xyz").hexdigest()
        self.assertEqual(sig, expected)

        payload = {
            "event": "transaction.updated",
            "data": {"transaction": {"id": "tx-1", "status": "APPROVED", "amount_in_cents": 3990000}},
            "signature": {
                "properties": ["transaction.id", "transaction.status", "transaction.amount_in_cents"],
            },
            "timestamp": 1700000000,
        }
        checksum = hashlib.sha256(b"tx-1APPROVED39900001700000000test_events_secret").hexdigest()
        self.assertTrue(verify_wompi_event_checksum(payload, "test_events_secret", checksum))
        self.assertFalse(verify_wompi_event_checksum(payload, "wrong_secret", checksum))

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_approved_order_provisions_customer_user_and_password_setup_link(self):
        from django.contrib.auth import get_user_model
        from django.core import mail
        from .wompi_checkout import _sync_order_status

        User = get_user_model()
        order = CheckoutOrder.objects.create(
            reference="NVV-TEST-PROV-1",
            environment="sandbox",
            offer_kind="plan",
            offer_id=self.plan.id,
            offer_name=self.plan.name,
            billing_cycle="monthly",
            currency="COP",
            amount_in_cents=3990000,
            selected_method_key="nequi",
            wompi_payment_type="NEQUI",
            billing_data={
                "person_type": "juridica",
                "document_type": "NIT",
                "document_number": "901234567",
                "verification_digit": "7",
                "legal_name": "Empresa Demo S.A.S.",
                "email": "facturas@empresademo.co",
                "phone": "3001234567",
                "department": "Antioquia",
                "city": "Medellín",
                "address": "Cra 43A # 1-50",
                "tax_regime": "responsable_iva",
            },
            account_data={
                "same_as_billing": False,
                "first_name": "Sofía",
                "last_name": "Gómez",
                "document_type": "CC",
                "document_number": "1020345678",
                "email": "sofia@empresademo.co",
                "phone": "3112223344",
            },
        )

        _sync_order_status(order, {"id": "tx-ok-1", "status": "APPROVED", "payment_method_type": "NEQUI"})
        order.refresh_from_db()
        self.assertEqual(order.status, CheckoutOrder.Status.APPROVED)
        self.assertIsNotNone(order.provisioned_user_id)
        self.assertIsNotNone(order.provisioned_tenant_id)
        self.assertIsNotNone(order.provisioned_company_id)
        self.assertIsNotNone(order.provisioned_subscription_id)
        self.assertIsNotNone(order.welcome_email_sent_at)

        sub = order.provisioned_subscription
        self.assertEqual(sub.status, "active")
        self.assertEqual(sub.tenant_id, order.provisioned_tenant_id)
        self.assertEqual(sub.payments.filter(status="confirmed", provider="wompi").count(), 1)
        self.assertGreater(sub.current_period_end, sub.current_period_start)

        user = User.objects.get(pk=order.provisioned_user_id)
        self.assertEqual(user.email, "sofia@empresademo.co")
        self.assertEqual(user.username, "1020345678")
        self.assertFalse(user.is_staff)
        self.assertTrue(user.has_usable_password())
        self.assertTrue(user.must_change_password)

        # Email sent with username (document number) + temporary password + /login link
        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual(sent.to, ["sofia@empresademo.co"])
        self.assertIn("1020345678", sent.body)
        self.assertIn("facturas@empresademo.co", sent.body)
        self.assertIn("Contraseña temporal:", sent.body)
        self.assertIn("/login", sent.body)

        temp_password = sent.body.split("Contraseña temporal:")[1].splitlines()[0].strip()
        self.assertTrue(user.check_password(temp_password))

        # Login succeeds with document number + temporary password, returning must_change_password=True
        login_res = self.client.post(
            "/api/auth/token/",
            {"email": "1020345678", "password": temp_password},
            format="json",
        )
        self.assertEqual(login_res.status_code, 200, login_res.data)
        self.assertTrue(login_res.data["user"]["must_change_password"])

        # Before changing password, portal access is blocked and reusing temp password is rejected
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {login_res.data['access']}")
        portal_blocked = self.client.get("/api/auth/portal-context/")
        self.assertEqual(portal_blocked.status_code, 403, portal_blocked.data)
        self.assertEqual(portal_blocked.data.get("code"), "password_change_required")

        same_pwd_res = self.client.post(
            "/api/auth/change-password/",
            {
                "current_password": temp_password,
                "password": temp_password,
                "password_confirm": temp_password,
            },
            format="json",
        )
        self.assertEqual(same_pwd_res.status_code, 400, same_pwd_res.data)

        # Changing password clears must_change_password and invalidates existing refresh tokens
        pwd_res = self.client.post(
            "/api/auth/change-password/",
            {
                "current_password": temp_password,
                "password": "PasswordFuerte2026*",
                "password_confirm": "PasswordFuerte2026*",
            },
            format="json",
        )
        self.assertEqual(pwd_res.status_code, 200, pwd_res.data)
        user.refresh_from_db()
        self.assertTrue(user.check_password("PasswordFuerte2026*"))
        self.assertFalse(user.must_change_password)
        self.client.credentials()

        # Refresh token from temporary session is blacklisted
        refresh_res = self.client.post(
            "/api/auth/token/refresh/",
            {"refresh": login_res.data["refresh"]},
            format="json",
        )
        self.assertEqual(refresh_res.status_code, 401, refresh_res.data)

        # Old temporary password no longer works; new password logs in without modal flag
        old_login = self.client.post(
            "/api/auth/token/",
            {"email": "1020345678", "password": temp_password},
            format="json",
        )
        self.assertEqual(old_login.status_code, 401)
        new_login = self.client.post(
            "/api/auth/token/",
            {"email": "1020345678", "password": "PasswordFuerte2026*"},
            format="json",
        )
        self.assertEqual(new_login.status_code, 200, new_login.data)
        self.assertFalse(new_login.data["user"]["must_change_password"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {new_login.data['access']}")
        portal_ok = self.client.get("/api/auth/portal-context/")
        self.assertEqual(portal_ok.status_code, 200, portal_ok.data)
        self.client.credentials()

        # Idempotency: re-syncing APPROVED must NOT send a duplicate email
        _sync_order_status(order, {"id": "tx-ok-1", "status": "APPROVED", "payment_method_type": "NEQUI"})
        self.assertEqual(len(mail.outbox), 1)

    def test_charge_bancolombia_uses_person_and_surfaces_422_without_502(self):
        from unittest.mock import patch
        from apps.dian.matias_service import encrypt_secret
        from apps.billing.wompi_checkout import _extract_wompi_error, _normalize_wompi_phone, _sanitize_payment_description

        self.cfg.encrypted_private_key = encrypt_secret("prv_test_demo_secret")
        self.cfg.encrypted_integrity_secret = encrypt_secret("test_integrity_secret")
        self.cfg.save(update_fields=["encrypted_private_key", "encrypted_integrity_secret"])

        self.assertEqual(_normalize_wompi_phone("3001234567"), "+573001234567")
        self.assertEqual(len(_sanitize_payment_description("Plan 'Nuvvi' " + "x" * 80)), 64)
        self.assertNotIn("'", _sanitize_payment_description("Plan 'Nuvvi'"))
        msg, err_type = _extract_wompi_error(
            {"error": {"type": "INPUT_VALIDATION_ERROR", "messages": {"payment_method": ["user_type inválido"]}}}
        )
        self.assertEqual(err_type, "INPUT_VALIDATION_ERROR")
        self.assertIn("payment_method", msg)

        order = CheckoutOrder.objects.create(
            reference="NVV-TEST-BC-01",
            offer_kind="plan",
            offer_id=self.plan.id,
            offer_name=self.plan.name,
            billing_cycle="monthly",
            amount_in_cents=9900000,
            currency="COP",
            selected_method_key="bancolombia_transfer",
            wompi_payment_type="BANCOLOMBIA_TRANSFER",
            billing_data={
                "person_type": "juridica",
                "document_type": "NIT",
                "document_number": "901234567",
                "legal_name": "Empresa Demo SAS",
                "email": "facturas@empresademo.co",
                "phone": "3001234567",
            },
        )

        with patch("apps.billing.wompi_checkout._http_json") as http_mock:
            http_mock.return_value = (
                422,
                {"error": {"type": "INPUT_VALIDATION_ERROR", "messages": {"reference": ["La referencia ya existe"]}}},
            )
            res = self.client.post(
                f"/api/public/checkout/orders/{order.reference}/charge/",
                {"acceptance_token": "tok_test_abc", "payment_data": {}},
                format="json",
            )
            self.assertEqual(res.status_code, 422, res.data)
            self.assertIn("La referencia ya existe", res.data["detail"])
            sent_payload = http_mock.call_args.kwargs["payload"]
            self.assertEqual(sent_payload["payment_method"]["user_type"], "PERSON")
            self.assertEqual(sent_payload["customer_data"]["phone_number"], "+573001234567")

    @override_settings(
        EMAIL_DELIVERY_PROVIDER="brevo",
        BREVO_API_KEY="xkeysib-test-key",
        EMAIL_FROM_ADDRESS="facturacion@nuvvi.cloud",
        EMAIL_FROM_NAME="NUVVI",
    )
    def test_monthly_plan_charges_certificate_with_hidden_adjustment_and_sends_brevo_email(self):
        from decimal import Decimal
        from unittest.mock import patch
        from apps.billing.wompi_checkout import _resolve_offer, _sync_order_status
        from apps.invoicing.platform_issuer import create_subscription_invoice_for_order
        from apps.plans.pricing import compute_online_certificate_fee

        self.plan.monthly_price = Decimal("49900.00")
        self.plan.yearly_price = Decimal("499000.00")
        self.plan.monthly_certificate_fee = Decimal("119000.00")
        self.plan.certificate_included_annual = True
        self.plan.save()

        self.assertEqual(compute_online_certificate_fee(Decimal("119000.00")), Decimal("126140.00"))

        monthly = _resolve_offer("plan", self.plan.id, "monthly")
        self.assertEqual(monthly["plan_amount_in_cents"], 4990000)
        self.assertEqual(monthly["certificate_amount_in_cents"], 12614000)
        self.assertEqual(monthly["amount_in_cents"], 17604000)
        self.assertFalse(monthly["certificate_included"])

        yearly = _resolve_offer("plan", self.plan.id, "yearly")
        self.assertEqual(yearly["plan_amount_in_cents"], 49900000)
        self.assertEqual(yearly["certificate_amount_in_cents"], 0)
        self.assertEqual(yearly["amount_in_cents"], 49900000)
        self.assertTrue(yearly["certificate_included"])

        order = CheckoutOrder.objects.create(
            reference="NVV-CERT-001",
            offer_kind="plan",
            offer_id=self.plan.id,
            offer_name=self.plan.name,
            billing_cycle="monthly",
            currency="COP",
            amount_in_cents=monthly["amount_in_cents"],
            selected_method_key="nequi",
            wompi_payment_type="NEQUI",
            billing_data={
                "person_type": "juridica",
                "document_type": "NIT",
                "document_number": "901234567",
                "legal_name": "Empresa Certificado SAS",
                "email": "facturas@certificado.co",
                "phone": "3001234567",
                "department": "Meta",
                "city": "Villavicencio",
                "address": "Cra 1 # 2-3",
                "tax_regime": "responsable_iva",
            },
            wompi_response_snapshot={
                "pricing": {
                    "plan_amount_in_cents": monthly["plan_amount_in_cents"],
                    "plan_price": monthly["plan_price"],
                    "certificate_amount_in_cents": monthly["certificate_amount_in_cents"],
                    "certificate_price": monthly["certificate_price"],
                    "certificate_included": False,
                    "total_amount_in_cents": monthly["amount_in_cents"],
                }
            },
        )

        with patch("apps.invoicing.email_providers.BrevoEmailProvider.send", return_value="brevo-msg-999") as brevo_send:
            _sync_order_status(order, {"id": "tx-cert-1", "status": "APPROVED", "payment_method_type": "NEQUI"})
            order.refresh_from_db()
            self.assertEqual(order.wompi_response_snapshot["pricing"]["certificate_amount_in_cents"], 12614000)
            self.assertTrue(brevo_send.called)
            email_payload = brevo_send.call_args.args[0]
            self.assertIn("126.140", email_payload.text_body)
            self.assertNotIn("6%", email_payload.text_body)
            self.assertNotIn("6%", email_payload.html_body)

        sub = order.provisioned_subscription
        self.assertEqual(sub.price_snapshot, Decimal("49900.00"))
        payment = sub.payments.get(provider="wompi")
        self.assertEqual(payment.amount, Decimal("176040.00"))
        self.assertEqual(payment.external_evidence["certificate_amount"], "126140.00")

        from apps.billing.models import SubscriptionCertificateCharge
        cert_charge = SubscriptionCertificateCharge.objects.get(tenant_id=sub.tenant_id)
        self.assertEqual(cert_charge.status, SubscriptionCertificateCharge.Status.PAID)
        self.assertEqual(cert_charge.amount_cop, 126140)
        self.assertEqual(cert_charge.billing_cycle, "monthly")

        inv = create_subscription_invoice_for_order(order, auto_emit=False)
        self.assertIsNotNone(inv)
        self.assertEqual(inv.lines.count(), 2)
        self.assertEqual(inv.total, Decimal("176040.00"))

    def test_approved_order_reactivates_archived_company_and_updates_data(self):
        from django.contrib.auth import get_user_model
        from django.core import mail
        from django.utils import timezone
        from apps.billing.wompi_checkout import _sync_order_status
        from apps.companies.models import Company
        from apps.leads.models import Lead
        from apps.tenants.models import Tenant

        User = get_user_model()
        old_user = User.objects.create_user(
            email="alejo.test@nuvvi.co",
            password="OldPassword123!",
            full_name="Maria Paula Old",
            admin_role=User.ROLE_COMPANY,
            is_active=False,
        )
        old_tenant = Tenant.objects.create(
            name="Maria Paula Old",
            legal_name="Maria Paula Old",
            nit="1006858288",
            email="alejo.test@nuvvi.co",
            phone="+573000000000",
            status=Tenant.Status.SUSPENDED,
        )
        archived_company = Company.objects.create(
            tenant=old_tenant,
            environment="sandbox",
            legal_name="Maria Paula Old",
            nit="1006858288",
            email="alejo.test@nuvvi.co",
            owner_first_name="Maria Paula",
            owner_last_name="Old",
            owner_user=old_user,
            country_id="",
            city_id="",
            address="Dir antigua",
            mobile="+573000000000",
            local_status=Company.LOCAL_ARCHIVED,
            archived_at=timezone.now(),
        )
        lead = Lead.objects.create(
            first_name="Alejandro",
            last_name="Martinez",
            email="alejo.test@nuvvi.co",
            phone="3003117559",
            company_name="HENNESY",
            document_type="CC",
            document_number="1006858288",
            source="comenzar",
            funnel_stage=Lead.FunnelStage.PENDING_PAYMENT,
            status=Lead.Status.TO_CONTACT,
        )
        order = CheckoutOrder.objects.create(
            reference="NVV-REACTIVATE-01",
            environment="sandbox",
            offer_kind="plan",
            offer_id=self.plan.id,
            offer_name=self.plan.name,
            billing_cycle="monthly",
            amount_in_cents=17604000,
            currency="COP",
            selected_method_key="nequi",
            wompi_payment_type="NEQUI",
            lead=lead,
            billing_data={
                "person_type": "natural",
                "document_type": "CC",
                "document_number": "1006858288",
                "legal_name": "HENNESY",
                "email": "alejo.test@nuvvi.co",
                "phone": "3003117559",
                "department": "Meta",
                "city": "Villavicencio",
                "address": "Calle Nueva 10-20",
                "tax_regime": "no_responsable_iva",
            },
            account_data={"same_as_billing": True},
            wompi_response_snapshot={
                "pricing": {
                    "plan_amount_in_cents": 4990000,
                    "certificate_amount_in_cents": 12614000,
                    "certificate_included": False,
                }
            },
        )

        mail.outbox.clear()
        _sync_order_status(order, {"id": "tx-react-1", "status": "APPROVED", "payment_method_type": "NEQUI"})
        order.refresh_from_db()
        archived_company.refresh_from_db()
        old_tenant.refresh_from_db()
        old_user.refresh_from_db()
        lead.refresh_from_db()

        self.assertEqual(order.provisioned_company_id, archived_company.pk)
        self.assertIsNone(archived_company.archived_at)
        self.assertEqual(archived_company.local_status, Company.LOCAL_ACTIVE)
        self.assertEqual(archived_company.legal_name, "HENNESY")
        self.assertEqual(archived_company.address, "Calle Nueva 10-20")
        self.assertEqual(old_tenant.status, Tenant.Status.ACTIVE)
        self.assertEqual(old_tenant.legal_name, "HENNESY")
        self.assertTrue(old_user.is_active)
        self.assertTrue(old_user.must_change_password)
        self.assertEqual(old_user.username, "1006858288")
        self.assertIsNotNone(order.provisioned_subscription_id)
        self.assertEqual(order.provisioned_subscription.payments.count(), 1)
        self.assertEqual(lead.status, Lead.Status.CONVERTED)
        self.assertEqual(lead.funnel_stage, Lead.FunnelStage.COMPLETED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Contraseña temporal", mail.outbox[0].body)

        # Public status endpoint reports provisioned=True
        status_res = self.client.get(f"/api/public/checkout/orders/{order.reference}/status/")
        self.assertEqual(status_res.status_code, 200)
        self.assertTrue(status_res.data["order"]["provisioned"])
        self.assertTrue(status_res.data["order"]["account_created"])
        self.assertTrue(status_res.data["order"]["subscription_created"])

    def test_invoice_snapshot_resolves_real_matias_city_and_department_ids(self):
        from unittest.mock import patch
        from apps.invoicing.platform_issuer import _resolve_matias_customer_fiscal_ids

        fake_catalogs = {
            "countries": [{"id": 45, "country_name": "Colombia", "abbreviation_A2": "CO"}],
            "departments": [{"id": 20, "name_department": "Meta"}],
            "cities": [
                {"id": 50001, "name_city": "Villavicencio", "department_id": 20},
                {"id": 11001, "name_city": "Bogotá D.C.", "department_id": 11},
            ],
            "identity_documents": [
                {"id": 3, "abbreviation": "CC", "code": "13"},
                {"id": 6, "abbreviation": "NIT", "code": "31"},
            ],
        }
        with patch("apps.companies.serializers.fetch_catalogs", return_value=fake_catalogs):
            resolved = _resolve_matias_customer_fiscal_ids(
                "sandbox",
                doc_type="CC",
                department_name="Meta",
                city_name="Villavicencio",
                customer_company=None,
            )
            self.assertEqual(resolved["identity_document_id"], "3")
            self.assertEqual(resolved["country_id"], "45")
            self.assertEqual(resolved["department_id"], "20")
            self.assertEqual(resolved["city_id"], "50001")

            missing = _resolve_matias_customer_fiscal_ids(
                "sandbox",
                doc_type="CC",
                department_name="Meta",
                city_name="Ciudad Inexistente",
                customer_company=None,
            )
            self.assertEqual(missing["city_id"], "")

    def test_platform_issuer_readiness_validates_real_requirements(self):
        from apps.companies.models import Company
        from apps.invoicing.fiscal import _evaluate_platform_issuer_readiness

        issuer = Company.objects.create(
            tenant=None,
            environment="sandbox",
            is_platform_issuer=True,
            legal_name="Nuvvi Casa de Software",
            nit="1006116883",
            email="casa@nuvvi.cloud",
            owner_first_name="Maria",
            owner_last_name="Ramirez",
            country_id="45",
            city_id="1",
            address="Carrera 6 33 33",
            mobile="3001112222",
            local_status=Company.LOCAL_ACTIVE,
            onboarding_status=Company.ONBOARDING_TAX_INFORMATION_PENDING,
        )

        # Fail-closed when connection or active resolution is missing
        ready, issues = _evaluate_platform_issuer_readiness(
            issuer, active_resolution=None, connection_ok=True, cert_status="warning"
        )
        self.assertFalse(ready)
        self.assertTrue(issues)

        # Fail-closed in production without valid cert
        ready, issues = _evaluate_platform_issuer_readiness(
            issuer,
            active_resolution={"resolution_number": "18760000001"},
            connection_ok=True,
            cert_status="error",
        )
        self.assertFalse(ready)
        self.assertTrue(issues)

        # Ready in sandbox when real connection + active FEV resolution pass (Test Cert warning allowed)
        ready, issues = _evaluate_platform_issuer_readiness(
            issuer,
            active_resolution={"resolution_number": "18760000001"},
            connection_ok=True,
            cert_status="warning",
        )
        self.assertTrue(ready)
        self.assertEqual(issues, [])
        issuer.refresh_from_db()
        self.assertEqual(issuer.onboarding_status, Company.ONBOARDING_READY_TO_INVOICE)

    def test_normalize_matias_mobile_strips_plus_and_country_code(self):
        from apps.invoicing.platform_issuer import _normalize_matias_mobile

        self.assertEqual(_normalize_matias_mobile("+573003117559"), "3003117559")
        self.assertEqual(_normalize_matias_mobile("+57 300 311 7559"), "3003117559")
        self.assertEqual(_normalize_matias_mobile("573003117559"), "3003117559")
        self.assertEqual(_normalize_matias_mobile("3003117559"), "3003117559")
        self.assertEqual(_normalize_matias_mobile("12345"), "")
        self.assertEqual(_normalize_matias_mobile(""), "")

    def test_resolve_company_matias_catalog_fields_maps_cc_and_natural_person(self):
        from unittest.mock import patch
        from apps.billing.wompi_provisioning import resolve_company_matias_catalog_fields

        fake_catalogs = {
            "countries": [{"id": 45, "country_name": "Colombia", "abbreviation_A2": "CO"}],
            "departments": [{"id": 20, "name_department": "Meta"}],
            "cities": [{"id": 50001, "name_city": "Villavicencio", "department_id": 20}],
            "identity_documents": [
                {"id": 3, "abbreviation": "CC", "code": "13", "document_name": "Cédula de ciudadanía"},
                {"id": 6, "abbreviation": "NIT", "code": "31", "document_name": "NIT"},
            ],
            "organization_types": [
                {"id": 1, "code": "1", "type_organization": "Persona Jurídica"},
                {"id": 2, "code": "2", "type_organization": "Persona Natural"},
            ],
        }
        with patch("apps.companies.serializers.fetch_catalogs", return_value=fake_catalogs):
            res = resolve_company_matias_catalog_fields(
                "sandbox",
                {
                    "document_type": "CC",
                    "person_type": "natural",
                    "department": "Meta",
                    "city": "Villavicencio",
                },
            )
            self.assertEqual(res["identity_document_id"], "3")
            self.assertEqual(res["identity_document_code"], "CC")
            self.assertEqual(res["organization_type_id"], "2")
            self.assertEqual(res["organization_type_code"], "2")
            self.assertEqual(res["country_id"], "45")
            self.assertEqual(res["department_id"], "20")
            self.assertEqual(res["city_id"], "50001")

    def test_update_company_sends_put_when_only_fiscal_ids_change(self):
        import json
        from unittest.mock import MagicMock, patch
        from apps.companies.models import Company, CompanyProviderLink
        from apps.companies.services import CompanyApplicationService

        company = Company.objects.create(
            tenant=None,
            environment="sandbox",
            legal_name="HENNESY",
            nit="1006858288",
            email="fiscal.test@nuvvi.co",
            owner_first_name="Alejandro",
            owner_last_name="Martinez",
            country_id="45",
            city_id="50001",
            address="Calle 1",
            mobile="3003117559",
            identity_document_id="6",
            identity_document_code="NIT",
            organization_type_id="1",
            organization_type_code="1",
            local_status=Company.LOCAL_ACTIVE,
        )
        CompanyProviderLink.objects.create(
            company=company,
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            environment="sandbox",
            matias_company_id="99",
            matias_client_uuid="uuid-alejandro-99",
            enabled_in_provider=True,
            provider_status=CompanyProviderLink.STATUS_REGISTERED,
        )
        fake_client = MagicMock()
        fake_client.update_company.return_value = {"ok": True, "status_code": 200, "data": {"success": True}}
        fake_client.get_company.return_value = {"ok": True, "status_code": 200, "data": {"data": {"client_uuid": "uuid-alejandro-99", "company_name": "HENNESY", "dni": "1006858288", "email": "fiscal.test@nuvvi.co", "is_active": 1}}}

        service = CompanyApplicationService(environment="sandbox", user=None, request=None)
        service.client = fake_client
        service.update_company(
            company,
            data={
                "identity_document_id": "3",
                "identity_document_code": "CC",
                "organization_type_id": "2",
                "organization_type_code": "2",
                "organization_type_name": "Persona Natural",
            },
        )
        self.assertTrue(fake_client.update_company.called)
        sent_records = json.loads(fake_client.update_company.call_args.kwargs["payload"]["records"])
        self.assertEqual(sent_records["identity_document_id"], 3)
        self.assertEqual(sent_records["type_organization_id"], 2)

    def test_uncertain_invoice_safe_recovery_404_releases_and_500_stays_uncertain(self):
        import uuid
        from decimal import Decimal
        from unittest.mock import patch
        from apps.companies.models import Company
        from apps.invoicing.emission import resolve_uncertain_invoice_for_retry
        from apps.invoicing.models import InvoiceEmissionAttempt, SalesInvoice

        issuer = Company.objects.create(
            tenant=None,
            environment="sandbox",
            is_platform_issuer=True,
            legal_name="Nuvvi Casa",
            nit="1006116883",
            email="casa.unc@nuvvi.cloud",
            owner_first_name="Maria",
            owner_last_name="Ramirez",
            country_id="45",
            city_id="1",
            address="Carrera 6",
            mobile="3001112222",
            local_status=Company.LOCAL_ACTIVE,
            onboarding_status=Company.ONBOARDING_READY_TO_INVOICE,
        )
        old_uuid = uuid.uuid4()
        invoice = SalesInvoice.objects.create(
            company=issuer,
            environment="sandbox",
            customer_name="HENNESY",
            customer_dni="1006858288",
            status=SalesInvoice.STATUS_UNCERTAIN,
            document_uuid=old_uuid,
            total=Decimal("176040.00"),
            subtotal_net=Decimal("176040.00"),
            subtotal_gross=Decimal("176040.00"),
        )
        InvoiceEmissionAttempt.objects.create(
            invoice=invoice,
            company=issuer,
            environment="sandbox",
            document_uuid=old_uuid,
            attempt_number=1,
            status=InvoiceEmissionAttempt.STATUS_UNCERTAIN,
        )

        # 500 error MUST remain UNCERTAIN (fail-closed)
        with patch("apps.invoicing.emission._connection", return_value=(object(), None)), \
             patch("apps.invoicing.emission.decrypt_secret", return_value="tok"), \
             patch("apps.dian.fiscal_engine.query_matias_status", return_value={
                 "classification": "uncertain",
                 "extracted": {},
                 "response": {"ok": False, "status_code": 500, "data": {}, "error": "Server error"},
             }):
            res_500 = resolve_uncertain_invoice_for_retry(invoice, document_number=3)
            self.assertEqual(res_500["action"], "still_uncertain")
            invoice.refresh_from_db()
            self.assertEqual(invoice.status, SalesInvoice.STATUS_UNCERTAIN)

        # Explicit 404 releases invoice to DRAFT with rotated UUID and FAILED history attempt
        with patch("apps.invoicing.emission._connection", return_value=(object(), None)), \
             patch("apps.invoicing.emission.decrypt_secret", return_value="tok"), \
             patch("apps.dian.fiscal_engine.query_matias_status", return_value={
                 "classification": "uncertain",
                 "extracted": {},
                 "response": {"ok": False, "status_code": 404, "data": {"success": False, "message": "Not found"}, "error": "Not found"},
             }):
            res_404 = resolve_uncertain_invoice_for_retry(invoice, document_number=3)
            self.assertEqual(res_404["action"], "released_for_retry")
            invoice.refresh_from_db()
            self.assertEqual(invoice.status, SalesInvoice.STATUS_DRAFT)
            self.assertNotEqual(invoice.document_uuid, old_uuid)
            self.assertEqual(
                invoice.emission_attempts.first().status,
                InvoiceEmissionAttempt.STATUS_FAILED,
            )

    def test_matias_200_datarecord_null_confirms_not_found_strictly(self):
        from apps.invoicing.emission import _response_confirms_not_found

        # Documented MATIAS contract for missing UUID on GET /documents/{uuid}
        self.assertTrue(
            _response_confirms_not_found(
                {"ok": True, "status_code": 200, "data": {"dataRecord": None, "success": True}}
            )
        )
        # Must NOT match when used on /status/zip or /status/document
        self.assertFalse(
            _response_confirms_not_found(
                {"ok": True, "status_code": 200, "data": {"dataRecord": None, "success": True}},
                used_uuid_lookup=False,
            )
        )
        # Ambiguous 200 responses remain fail-closed
        self.assertFalse(_response_confirms_not_found({"ok": True, "status_code": 200, "data": {"success": True}}))
        self.assertFalse(_response_confirms_not_found({"ok": True, "status_code": 200, "data": {"dataRecord": {}, "success": True}}))
        self.assertFalse(_response_confirms_not_found({"ok": True, "status_code": 200, "data": {"dataRecord": None, "success": False}}))
        self.assertFalse(_response_confirms_not_found({"ok": True, "status_code": 200, "data": {"dataRecord": None, "data": {"id": 1}, "success": True}}))

    def test_has_local_invoice_number_collision_uses_real_salesinvoice_fields(self):
        from decimal import Decimal
        from apps.companies.models import Company
        from apps.invoicing.fiscal import has_local_invoice_number_collision
        from apps.invoicing.models import InvoiceFiscalPreparation, SalesInvoice

        issuer = Company.objects.create(
            tenant=None,
            environment="sandbox",
            is_platform_issuer=True,
            legal_name="Nuvvi Casa",
            nit="1006116883",
            email="casa.col@nuvvi.cloud",
            owner_first_name="Maria",
            owner_last_name="Ramirez",
            country_id="45",
            city_id="1",
            address="Carrera 6",
            mobile="3001112222",
            local_status=Company.LOCAL_ACTIVE,
            onboarding_status=Company.ONBOARDING_READY_TO_INVOICE,
        )
        inv = SalesInvoice.objects.create(
            company=issuer,
            environment="sandbox",
            customer_name="Cliente Test",
            customer_dni="900000001",
            status=SalesInvoice.STATUS_VALIDATED,
            prefix="FEV",
            number="2",
            fiscal_number="FEV2",
            total=Decimal("100.00"),
            subtotal_net=Decimal("100.00"),
            subtotal_gross=Decimal("100.00"),
        )
        InvoiceFiscalPreparation.objects.create(
            invoice=inv,
            company=issuer,
            environment="sandbox",
            invoice_version=1,
            resolution_id="1",
            resolution_number="18760000001",
            prefix="FEV",
            payload_hash="a" * 64,
            payload={},
        )
        self.assertTrue(
            has_local_invoice_number_collision(
                issuer,
                environment="sandbox",
                prefix="FEV",
                document_number=2,
                resolution_number="18760000001",
            )
        )
        self.assertFalse(
            has_local_invoice_number_collision(
                issuer,
                environment="sandbox",
                prefix="FEV",
                document_number=3,
                resolution_number="18760000001",
            )
        )

    def test_ensure_remote_company_creates_new_client_idempotently(self):
        from unittest.mock import MagicMock, patch
        from apps.companies.models import Company, CompanyProviderLink
        from apps.companies.services import CompanyApplicationService
        from apps.dian.matias_service import encrypt_secret
        from apps.dian.models import MatiasConnection

        conn, _ = MatiasConnection.objects.update_or_create(
            environment="sandbox",
            defaults={
                "enabled": True,
                "base_url": "https://api-v2.matias-api.com/api/ubl2.1",
                "parent_company_uuid": "parent-uuid-001",
                "encrypted_access_token": encrypt_secret("fake-token"),
            },
        )
        company = Company.objects.create(
            tenant=None,
            environment="sandbox",
            legal_name="Nuevo Cliente Ficticio",
            nit="900555666",
            email="nuevo@ficticio.co",
            owner_first_name="Nuevo",
            owner_last_name="Cliente",
            identity_document_id="7",
            identity_document_code="CC",
            organization_type_id="2",
            accounting_regime_id="2",
            fiscal_regime_id="5",
            country_id="45",
            department_id="50",
            city_id="829",
            address="Calle 10 # 20-30",
            mobile="+573001112233",
            local_status=Company.LOCAL_ACTIVE,
        )

        service = CompanyApplicationService(environment="sandbox", user=None, request=None)
        service.client = MagicMock()
        service.client.list_companies.return_value = {
            "ok": True,
            "status_code": 200,
            "endpoint": "/company/customers",
            "data": {"success": True, "dataRecords": {"data": [], "last_page": 1}},
        }
        service.client.create_company.return_value = {
            "ok": True,
            "status_code": 201,
            "endpoint": "/company/parent-uuid-001/customer",
            "data": {
                "success": True,
                "dataRecord": {
                    "client_uuid": "remote-new-uuid-999",
                    "company_name": "Nuevo Cliente Ficticio",
                    "dni": "900555666",
                    "email": "nuevo@ficticio.co",
                    "active": 1,
                },
            },
        }
        service.client.get_company.return_value = {
            "ok": True,
            "status_code": 200,
            "endpoint": "/company?client_uuid=remote-new-uuid-999",
            "data": {
                "success": True,
                "dataRecord": {
                    "client_uuid": "remote-new-uuid-999",
                    "company_name": "Nuevo Cliente Ficticio",
                    "dni": "900555666",
                    "email": "nuevo@ficticio.co",
                    "identity_document_id": 7,
                    "type_organization_id": 2,
                    "tax_regime_id": 2,
                    "tax_level_id": 5,
                    "city_id": 829,
                    "address": "Calle 10 # 20-30",
                    "active": 1,
                },
            },
        }

        with patch.object(service, "ensure_ready", return_value=conn):
            res = service.ensure_remote_company(company, password="TempPassword123!")
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["action"], "created")
            service.client.create_company.assert_called_once()
            sent_payload = service.client.create_company.call_args.kwargs["payload"]
            self.assertEqual(sent_payload["mobile"], "3001112233")
            self.assertEqual(sent_payload["identity_document_id"], 7)
            self.assertEqual(sent_payload["type_organization_id"], 2)
            self.assertEqual(sent_payload["tax_regime_id"], 2)
            self.assertEqual(sent_payload["tax_level_id"], 5)

            link = CompanyProviderLink.objects.get(company=company, environment="sandbox")
            self.assertEqual(link.matias_client_uuid, "remote-new-uuid-999")
            self.assertEqual(link.provider_status, CompanyProviderLink.STATUS_REGISTERED)
            self.assertTrue(link.enabled_in_provider)

            # Second run must NOT POST again (idempotent)
            res2 = service.ensure_remote_company(company, password="TempPassword123!")
            self.assertTrue(res2["ok"], res2)
            self.assertEqual(service.client.create_company.call_count, 1)

    def test_ensure_remote_company_fails_closed_when_catalog_ids_missing(self):
        from unittest.mock import MagicMock, patch
        from apps.companies.models import Company, CompanyProviderLink
        from apps.companies.services import CompanyApplicationService
        from apps.dian.matias_service import encrypt_secret
        from apps.dian.models import MatiasConnection

        conn, _ = MatiasConnection.objects.update_or_create(
            environment="sandbox",
            defaults={
                "enabled": True,
                "base_url": "https://api-v2.matias-api.com/api/ubl2.1",
                "parent_company_uuid": "parent-uuid-001",
                "encrypted_access_token": encrypt_secret("fake-token"),
            },
        )
        company = Company.objects.create(
            tenant=None,
            environment="sandbox",
            legal_name="Sin Catalogos",
            nit="900777888",
            email="sincatalogos@ficticio.co",
            owner_first_name="Sin",
            owner_last_name="Catalogos",
            local_status=Company.LOCAL_ACTIVE,
        )
        service = CompanyApplicationService(environment="sandbox", user=None, request=None)
        service.client = MagicMock()
        service.client.list_companies.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {"success": True, "dataRecords": {"data": [], "last_page": 1}},
        }
        with patch.object(service, "ensure_ready", return_value=conn):
            res = service.ensure_remote_company(company)
        self.assertFalse(res["ok"])
        self.assertEqual(res["action"], "missing_catalog_ids")
        service.client.create_company.assert_not_called()
        link = CompanyProviderLink.objects.get(company=company, environment="sandbox")
        self.assertEqual(link.last_error_code, "MISSING_CATALOG_IDS")

    def test_resolve_next_free_document_number_skips_fev3_and_fails_closed(self):
        from decimal import Decimal
        from unittest.mock import patch
        from apps.companies.models import Company
        from apps.invoicing.fiscal import resolve_next_free_document_number
        from apps.invoicing.models import SalesInvoice

        issuer = Company.objects.create(
            tenant=None,
            environment="sandbox",
            is_platform_issuer=True,
            legal_name="Nuvvi Casa Test",
            nit="1006116883",
            email="casa.next@nuvvi.cloud",
            owner_first_name="Maria",
            owner_last_name="Ramirez",
            country_id="45",
            city_id="1",
            address="Carrera 6",
            mobile="3001112222",
            local_status=Company.LOCAL_ACTIVE,
            onboarding_status=Company.ONBOARDING_READY_TO_INVOICE,
        )
        SalesInvoice.objects.create(
            company=issuer,
            environment="sandbox",
            customer_name="Cliente Prev",
            customer_dni="900000001",
            status=SalesInvoice.STATUS_VALIDATED,
            prefix="FEV",
            number="3",
            fiscal_number="FEV3",
            total=Decimal("100.00"),
            subtotal_net=Decimal("100.00"),
            subtotal_gross=Decimal("100.00"),
        )
        resolution = {
            "id": "1",
            "prefix": "FEV",
            "resolution_number": "18760000001",
            "range_from": 1,
            "range_up": 5000,
            "initial_number": 1,
        }

        with patch("apps.invoicing.fiscal._connection_context", return_value=(object(), None, "tok")), \
             patch("apps.dian.matias_service.matias_request", return_value={
                 "ok": True,
                 "status_code": 200,
                 "data": {
                     "success": True,
                     "dataRecords": {
                         "data": [
                             {"prefix": "FEV", "document_number": 1, "resolution_number": "18760000001"},
                             {"prefix": "FEV", "document_number": 2, "resolution_number": "18760000001"},
                             {"prefix": "FEV", "fiscal_number": "FEV3", "resolution_number": "18760000001"},
                         ],
                         "last_page": 1,
                     },
                 },
             }):
            res = resolve_next_free_document_number(issuer, resolution)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["document_number"], 4)
            self.assertEqual(res["max_remote"], 3)
            self.assertEqual(res["max_local"], 3)

        # Fail-closed when GET /documents errors
        with patch("apps.invoicing.fiscal._connection_context", return_value=(object(), None, "tok")), \
             patch("apps.dian.matias_service.matias_request", return_value={
                 "ok": False,
                 "status_code": 502,
                 "data": {},
                 "error": "Bad gateway",
             }):
            res_err = resolve_next_free_document_number(issuer, resolution)
            self.assertFalse(res_err["ok"])
            self.assertEqual(res_err["reason"], "remote_lookup_failed")

    def test_checkout_reused_email_different_nit_blocks_before_charge_and_never_reassigns(self):
        from unittest.mock import MagicMock, patch
        from django.core.exceptions import ValidationError
        from django.utils import timezone
        from apps.accounts.models import User
        from apps.billing.models import CheckoutOrder
        from apps.billing.wompi_checkout import validate_checkout_identity_conflicts
        from apps.billing.wompi_provisioning import provision_customer_account_for_order
        from apps.companies.models import Company
        from apps.companies.services import CompanyApplicationService, CompanyValidationError
        from apps.dian.matias_service import encrypt_secret
        from apps.dian.models import MatiasConnection
        from apps.tenants.models import Tenant

        old_user = User.objects.create_user(
            email="shared@nuvvi.co",
            username="1006858289",
            password="OldPassword123!",
            full_name="Cliente Archivado",
            identification_type="cc",
            identification_number="1006858289",
            is_active=False,
        )
        old_tenant = Tenant.objects.create(
            name="Archivado Old",
            legal_name="Archivado Old",
            nit="1006858289",
            email="shared@nuvvi.co",
            status=Tenant.Status.ACTIVE,
        )
        old_company = Company.objects.create(
            tenant=old_tenant,
            environment="sandbox",
            legal_name="Archivado Old",
            nit="1006858289",
            email="shared@nuvvi.co",
            owner_first_name="Cliente",
            owner_last_name="Archivado",
            owner_user=old_user,
            country_id="45",
            city_id="829",
            address="Dir antigua",
            mobile="+573000000000",
            local_status=Company.LOCAL_ARCHIVED,
            archived_at=timezone.now(),
        )

        # 1. Pre-checkout validation blocks BEFORE creating order/charging
        conflict = validate_checkout_identity_conflicts(
            {"document_number": "9999999902", "email": "shared@nuvvi.co"},
            {"same_as_billing": True},
            environment="sandbox",
        )
        self.assertIsNotNone(conflict)
        self.assertEqual(conflict[0], "email_conflict_local")

        # 2. Remote strict_nit lookup must NOT match archived 1006858289 by email alone
        svc = CompanyApplicationService(environment="sandbox", user=None, request=None)
        svc.client = MagicMock()
        svc.client.list_companies.return_value = {
            "ok": True,
            "status_code": 200,
            "data": {
                "success": True,
                "dataRecords": {
                    "data": [
                        {
                            "client_uuid": "old-uuid-1006858289",
                            "company_name": "Archivado Old",
                            "dni": "1006858289",
                            "email": "shared@nuvvi.co",
                            "is_active": 0,
                        }
                    ],
                    "last_page": 1,
                },
            },
        }
        with patch.object(svc, "update_linked_companies_count"):
            match, _ = svc.find_remote_match(nit="9999999902", email="shared@nuvvi.co", strict_nit=True)
            self.assertIsNone(match)

        # 3. Provisioning MUST NOT automatically reassign the archived user's or company's email
        order = CheckoutOrder.objects.create(
            reference="NVV-NEW-DOC-02",
            environment="sandbox",
            offer_kind="plan",
            offer_id=self.plan.id,
            offer_name=self.plan.name,
            billing_cycle="monthly",
            amount_in_cents=17604000,
            currency="COP",
            selected_method_key="nequi",
            wompi_payment_type="NEQUI",
            status=CheckoutOrder.Status.APPROVED,
            billing_data={
                "person_type": "natural",
                "document_type": "CC",
                "document_number": "9999999902",
                "legal_name": "Cliente Nuevo Dos",
                "email": "shared@nuvvi.co",
                "phone": "3009998877",
                "department": "Meta",
                "city": "Villavicencio",
                "address": "Calle 20 # 30-40",
                "tax_regime": "no_responsable_iva",
            },
            account_data={"same_as_billing": True},
        )
        with self.assertRaises(ValidationError):
            provision_customer_account_for_order(order.id)

        old_company.refresh_from_db()
        old_user.refresh_from_db()
        self.assertEqual(old_company.email, "shared@nuvvi.co")
        self.assertEqual(old_company.nit, "1006858289")
        self.assertEqual(old_user.email, "shared@nuvvi.co")
        self.assertEqual(old_user.identification_number, "1006858289")

        # 4. Sandbox-only helper refuses production strictly
        prod_conn, _ = MatiasConnection.objects.update_or_create(
            environment="production",
            defaults={
                "enabled": True,
                "base_url": "https://api-v2.matias-api.com/api/ubl2.1",
                "parent_company_uuid": "prod-parent-001",
                "encrypted_access_token": encrypt_secret("prod-tok"),
            },
        )
        prod_svc = CompanyApplicationService(environment="production", user=None, request=None)
        with patch.object(prod_svc, "ensure_ready", return_value=prod_conn):
            with self.assertRaises(CompanyValidationError):
                prod_svc.release_archived_matias_customer_email(
                    nit="1006858289",
                    new_email="archived-1006858289@nuvvi.cloud",
                )

    def test_start_emission_reuses_active_attempt_and_prepare_blocks_in_progress(self):
        import uuid as uuid_mod
        from decimal import Decimal
        from unittest.mock import patch
        from apps.companies.models import Company
        from apps.invoicing.emission import start_emission
        from apps.invoicing.fiscal import FiscalError, prepare_invoice
        from apps.invoicing.models import InvoiceEmissionAttempt, InvoiceFiscalPreparation, SalesInvoice

        issuer = Company.objects.create(
            tenant=None,
            environment="sandbox",
            is_platform_issuer=True,
            legal_name="Nuvvi Concurrency Test",
            nit="1006116883",
            email="casa.conc@nuvvi.cloud",
            owner_first_name="Maria",
            owner_last_name="Ramirez",
            country_id="45",
            city_id="1",
            address="Carrera 6",
            mobile="3001112222",
            local_status=Company.LOCAL_ACTIVE,
            onboarding_status=Company.ONBOARDING_READY_TO_INVOICE,
        )
        invoice = SalesInvoice.objects.create(
            company=issuer,
            environment="sandbox",
            customer_name="Cliente Concurrencia",
            customer_dni="9999999902",
            status=SalesInvoice.STATUS_PREPARED,
            document_uuid=uuid_mod.uuid4(),
            total=Decimal("176040.00"),
            subtotal_net=Decimal("176040.00"),
            subtotal_gross=Decimal("176040.00"),
            quota_state="platform_unlimited",
            version=1,
        )
        prep = InvoiceFiscalPreparation.objects.create(
            invoice=invoice,
            company=issuer,
            environment="sandbox",
            invoice_version=1,
            document_uuid=invoice.document_uuid,
            resolution_id="1",
            resolution_number="18760000001",
            prefix="FEV",
            payload_hash="b" * 64,
            payload={"document_number": 1001, "uuid": str(invoice.document_uuid)},
        )
        with patch("apps.invoicing.emission.reserve_resources"):
            att1 = start_emission(invoice, prep)
            att2 = start_emission(invoice, prep)
            self.assertEqual(att1.pk, att2.pk)
            self.assertEqual(InvoiceEmissionAttempt.objects.filter(invoice=invoice).count(), 1)

        # prepare_invoice must refuse to invalidate a preparation while an attempt is active
        SalesInvoice.objects.filter(pk=invoice.pk).update(status=SalesInvoice.STATUS_DRAFT)
        invoice.refresh_from_db()
        with patch("apps.invoicing.fiscal._connection_context", return_value=(object(), None, "tok")), \
             patch("apps.invoicing.fiscal.validate_resolution", return_value=({"id": "1", "resolution_number": "18760000001", "prefix": "FEV", "range_from": 1, "range_up": 5000, "active": True}, None)), \
             patch("apps.invoicing.fiscal._evaluate_platform_issuer_readiness", return_value=(True, [])), \
             patch("apps.invoicing.fiscal._validate_totals", return_value=(True, None)), \
             patch("apps.invoicing.fiscal.build_payload", return_value={"document_number": 1001, "uuid": str(invoice.document_uuid)}):
            with self.assertRaises(FiscalError) as ctx:
                prepare_invoice(invoice, resolution_id="1", document_number=1001)
            self.assertEqual(ctx.exception.code, "emission_in_progress")

    def test_welcome_email_failure_releases_atomic_claim(self):
        from unittest.mock import patch
        from apps.billing.models import CheckoutOrder
        from apps.billing.wompi_provisioning import provision_customer_account_for_order

        order = CheckoutOrder.objects.create(
            reference="NVV-EMAIL-RETRY-01",
            environment="sandbox",
            offer_kind="plan",
            offer_id=self.plan.id,
            offer_name=self.plan.name,
            billing_cycle="monthly",
            amount_in_cents=4990000,
            currency="COP",
            selected_method_key="nequi",
            wompi_payment_type="NEQUI",
            status=CheckoutOrder.Status.APPROVED,
            billing_data={
                "person_type": "natural",
                "document_type": "CC",
                "document_number": "9999999903",
                "legal_name": "Cliente Retry",
                "email": "retry.email@nuvvi.co",
                "phone": "3005554433",
                "department": "Meta",
                "city": "Villavicencio",
                "address": "Calle 30 # 10-20",
                "tax_regime": "no_responsable_iva",
            },
            account_data={"same_as_billing": True},
        )
        with patch("apps.billing.wompi_provisioning._sync_company_and_quota_with_matias"), \
             patch("apps.invoicing.platform_issuer.create_subscription_invoice_for_order"), \
             patch("apps.billing.wompi_provisioning._send_plan_activated_email", side_effect=RuntimeError("SMTP down")):
            provision_customer_account_for_order(order.id)
        order.refresh_from_db()
        self.assertIsNone(order.welcome_email_sent_at)
