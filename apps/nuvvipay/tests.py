from datetime import timedelta

from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator
from django.test import Client, SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.companies.models import Company
from apps.nuvvipay.consumers import NuvviPayConsumer
from apps.nuvvipay.models import NuvviPayConfig, NuvviPayDevice, NuvviPayMovement
from apps.plans.models import Plan
from apps.subscriptions.models import Subscription, SubscriptionPayment
from apps.tenants.models import Tenant, TenantUser


def make_company(user, name="Empresa NuvviPay", nit="900123456"):
    tenant = Tenant.objects.create(name=name, legal_name=name, nit=nit, email=f"{nit}@example.com", status=Tenant.Status.ACTIVE)
    TenantUser.objects.create(tenant=tenant, user=user, role=TenantUser.Role.OWNER, is_active=True)
    company = Company.objects.create(
        tenant=tenant,
        legal_name=name,
        trade_name=name,
        nit=nit,
        email=f"{nit}@example.com",
        owner_first_name="Ana",
        owner_last_name="Pérez",
        owner_user=user,
        country_id="CO",
        city_id="11001",
        address="Calle 1 # 2-3",
        mobile="3001234567",
    )
    return tenant, company


def make_subscription(tenant, plan, *, covered=True, status_value=Subscription.Status.ACTIVE):
    plan.refresh_from_db()
    start = timezone.now() - timedelta(days=1)
    end = start + timedelta(days=30)
    subscription = Subscription(
        tenant=tenant,
        plan=plan,
        status=status_value,
        billing_cycle=Subscription.BillingCycle.MONTHLY,
        current_period_start=start,
        current_period_end=end,
    )
    subscription.snapshot_current_plan()
    if plan.plan_type != Plan.PlanType.NUVVIPAY:
        subscription.limits_snapshot = {"invoicing": {"max_users": 3}}
    subscription.save()
    subscription.refresh_from_db()
    if covered:
        SubscriptionPayment.objects.create(
            subscription=subscription,
            period_start=start,
            period_end=end,
            payment_kind="initial",
            plan_name_snapshot=plan.name,
            amount=subscription.price_snapshot,
            currency="COP",
            payment_method="manual",
            status=SubscriptionPayment.Status.CONFIRMED,
            provider="test",
            provider_reference=f"ref-{subscription.pk}",
            external_evidence={"source": "test"},
            externally_verified_at=timezone.now() - timedelta(hours=1),
            paid_at=timezone.now() - timedelta(hours=1),
        )
    return subscription


class NuvviPayTestMixin:
    def setUp(self):
        super().setUp()
        self.plan = Plan.objects.create(
            code="nuvvipay-basic",
            name="Plan NuvviPay",
            monthly_price="100000.00",
            yearly_price="1000000.00",
            is_active=True,
        )
        self.owner = User.objects.create_user(
            "cliente@nuvvipay.test",
            "ClaveSegura123",
            full_name="Ana Pérez",
        )
        self.tenant, self.company = make_company(self.owner)
        self.subscription = make_subscription(self.tenant, self.plan)
        self.client = APIClient()


class NuvviPayCorsTests(SimpleTestCase):
    @override_settings(CORS_ALLOWED_ORIGINS=["https://nuvvi.cloud"])
    def test_preflight_allows_company_header_and_authorization(self):
        client = Client()
        response = client.options(
            "/api/nuvvipay/context/",
            HTTP_ORIGIN="https://nuvvi.cloud",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization, x-company-id",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("access-control-allow-origin"), "https://nuvvi.cloud")
        allowed = response.headers.get("access-control-allow-headers", "").lower()
        self.assertIn("authorization", allowed)
        self.assertIn("x-company-id", allowed)


class NuvviPayLoginAndAccessTests(NuvviPayTestMixin, TransactionTestCase):
    def test_mobile_login_requires_active_subscription(self):
        inactive_user = User.objects.create_user("sinplan@nuvvipay.test", "ClaveSegura123", full_name="Sin Plan")
        tenant, _company = make_company(inactive_user, "Empresa Sin Plan", "900999888")
        make_subscription(tenant, self.plan, covered=False, status_value=Subscription.Status.PENDING)

        api = APIClient()
        response = api.post(
            "/api/nuvvipay/app/login/",
            {"email": "sinplan@nuvvipay.test", "password": "ClaveSegura123"},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "subscription_required")
        self.assertNotIn("access", response.data)

    def test_mobile_login_allows_active_subscription_without_payment_coverage(self):
        user = User.objects.create_user("activo@nuvvipay.test", "ClaveSegura123", full_name="Activo Sin Cobertura")
        tenant, company = make_company(user, "Empresa Activa", "900555444")
        make_subscription(tenant, self.plan, covered=False, status_value=Subscription.Status.ACTIVE)

        response = APIClient().post(
            "/api/nuvvipay/app/login/",
            {"email": "activo@nuvvipay.test", "password": "ClaveSegura123"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn("access", response.data)
        self.assertTrue(response.data["subscription_active"])
        self.assertEqual(response.data["active_company"]["id"], str(company.id))

    def test_mobile_login_returns_tokens_context_and_config(self):
        api = APIClient()
        response = api.post(
            "/api/nuvvipay/app/login/",
            {
                "email": "cliente@nuvvipay.test",
                "password": "ClaveSegura123",
                "device_uid": "device-login-1",
                "name": "Google Pixel 9 Pro XL",
                "platform": "android",
                "app_version": "1.0.0",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn("access", response.data)
        self.assertIn("refresh", response.data)
        self.assertEqual(response.data["active_company"]["id"], str(self.company.id))
        self.assertTrue(response.data["subscription_active"])
        self.assertEqual(response.data["config"]["is_active"], True)
        self.assertEqual(response.data["websocket_path"], "/ws/nuvvipay/")
        self.assertEqual(response.data["user"]["email"], "cliente@nuvvipay.test")
        self.assertEqual(response.data["device_id"], response.data["device"]["id"])
        self.assertEqual(response.data["device_name"], "Google Pixel 9 Pro XL")
        device = NuvviPayDevice.objects.get(pk=response.data["device_id"])
        self.assertEqual(device.company_id, self.company.id)
        self.assertEqual(device.device_uid, "device-login-1")
        self.assertEqual(device.paired_by_id, self.owner.id)
        self.assertTrue(device.is_active)

    def test_mobile_login_auto_links_device_once_and_reactivates_it(self):
        payload = {
            "email": "cliente@nuvvipay.test",
            "password": "ClaveSegura123",
            "device_uid": "device-auto-1",
            "name": "Pixel 9 Pro XL",
            "platform": "android",
            "app_version": "1.0.0",
        }
        api = APIClient()
        first = api.post("/api/nuvvipay/app/login/", payload, format="json")
        self.assertEqual(first.status_code, 200, first.data)
        device_id = first.data["device_id"]
        self.assertEqual(NuvviPayDevice.objects.filter(company=self.company, device_uid="device-auto-1").count(), 1)

        payload["name"] = "Google Pixel 9 Pro XL"
        payload["app_version"] = "1.1.0"
        second = api.post("/api/nuvvipay/app/login/", payload, format="json")
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(second.data["device_id"], device_id)
        self.assertEqual(second.data["device_name"], "Google Pixel 9 Pro XL")
        self.assertEqual(NuvviPayDevice.objects.filter(company=self.company, device_uid="device-auto-1").count(), 1)

        NuvviPayDevice.objects.filter(pk=device_id).update(is_active=False, revoked_at=timezone.now())
        third = api.post("/api/nuvvipay/app/login/", payload, format="json")
        self.assertEqual(third.status_code, 200, third.data)
        device = NuvviPayDevice.objects.get(pk=device_id)
        self.assertTrue(device.is_active)
        self.assertIsNone(device.revoked_at)

    def test_authenticated_device_register_links_without_code(self):
        self.client.force_authenticate(self.owner)
        response = self.client.post(
            "/api/nuvvipay/app/device/",
            {
                "device_uid": "legacy-device",
                "name": "Google Pixel 9 Pro XL",
                "platform": "android",
                "app_version": "1.0.0",
            },
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.id),
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["device"]["name"], "Google Pixel 9 Pro XL")
        self.assertEqual(response.data["device"]["device_uid"], "legacy-device")
        self.assertTrue(NuvviPayDevice.objects.filter(company=self.company, device_uid="legacy-device", is_active=True).exists())

    def test_context_scopes_company_and_blocks_foreign_company(self):
        other = User.objects.create_user("otro@nuvvipay.test", "ClaveSegura123", full_name="Otro")
        _tenant, _company = make_company(other, "Empresa Otra", "900777666")
        self.client.force_authenticate(other)
        response = self.client.get(f"/api/nuvvipay/context/?company_id={self.company.id}")
        self.assertEqual(response.status_code, 403)

        self.client.force_authenticate(self.owner)
        response = self.client.get(f"/api/nuvvipay/context/?company_id={self.company.id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["company"]["nit"], self.company.nit)
        self.assertTrue(response.data["subscription_active"])
        self.assertEqual(response.data["devices"], [])
        self.assertEqual(response.data["stats"]["today_count"], 0)

    def test_config_patch_persists_and_rejects_empty_payload(self):
        self.client.force_authenticate(self.owner)
        response = self.client.patch(
            "/api/nuvvipay/config/",
            {"capture_sms": False, "local_alerts_enabled": False},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.id),
        )
        self.assertEqual(response.status_code, 200, response.data)
        config = NuvviPayConfig.objects.get(company=self.company)
        self.assertFalse(config.capture_sms)
        self.assertFalse(config.local_alerts_enabled)
        self.assertTrue(config.capture_notifications)
        empty = self.client.patch(
            "/api/nuvvipay/config/",
            {},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.id),
        )
        self.assertEqual(empty.status_code, 400)


class NuvviPayPairingAndMovementsTests(NuvviPayTestMixin, TransactionTestCase):
    def _pair_device(self, device_uid="device-001"):
        self.client.force_authenticate(self.owner)
        pairing = self.client.post(
            "/api/nuvvipay/pairing/",
            {},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.id),
        )
        self.assertEqual(pairing.status_code, 201, pairing.data)
        claim = self.client.post(
            "/api/nuvvipay/app/pairing/claim/",
            {
                "code": pairing.data["code"],
                "device_uid": device_uid,
                "name": "Pixel 9 · NuvviPay",
                "platform": "android",
                "app_version": "1.0.0",
            },
            format="json",
        )
        self.assertEqual(claim.status_code, 200, claim.data)
        return claim.data, pairing.data["code"]

    def test_pairing_code_claim_links_device_once_and_rejects_reuse(self):
        data, code = self._pair_device()
        device_id = data["device"]["id"]
        self.assertTrue(data["device"]["is_active"])
        self.assertTrue(NuvviPayDevice.objects.filter(pk=device_id, company=self.company).exists())

        reused = self.client.post(
            "/api/nuvvipay/app/pairing/claim/",
            {"code": code, "device_uid": "device-002", "platform": "android"},
            format="json",
        )
        self.assertEqual(reused.status_code, 400)
        self.assertEqual(reused.data["code"], "pairing_code_used")

    def test_pairing_claim_rejects_foreign_user(self):
        self.client.force_authenticate(self.owner)
        pairing = self.client.post("/api/nuvvipay/pairing/", {}, format="json", HTTP_X_COMPANY_ID=str(self.company.id))
        other = User.objects.create_user("intruso@nuvvipay.test", "ClaveSegura123", full_name="Intruso")
        make_company(other, "Empresa Intrusa", "900555444")
        self.client.force_authenticate(other)
        response = self.client.post(
            "/api/nuvvipay/app/pairing/claim/",
            {"code": pairing.data["code"], "device_uid": "device-x", "platform": "android"},
            format="json",
        )
        self.assertEqual(response.status_code, 403)

    def test_movement_create_is_idempotent_and_updates_stats(self):
        claim, _code = self._pair_device()
        device_id = claim["device"]["id"]
        payload = {
            "device_id": device_id,
            "client_event_id": "notification:15",
            "source": "nequi",
            "kind": "notification",
            "amount_cop": 50000,
            "sender_name": "Juan Pérez",
            "title": "Nequi",
            "body": "Recibiste $50.000 de Juan Pérez",
            "raw_text": "Nequi: Recibiste $50.000 de Juan Pérez",
            "received_at": timezone.now().isoformat(),
            "confidence": 0.95,
            "rule": "recibiste",
            "reason": "Ingreso detectado",
        }
        response = self.client.post(
            "/api/nuvvipay/movements/",
            payload,
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.id),
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(response.data["created"])
        movement_id = response.data["movement"]["id"]

        duplicate = self.client.post(
            "/api/nuvvipay/movements/",
            payload,
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.id),
        )
        self.assertEqual(duplicate.status_code, 200)
        self.assertTrue(duplicate.data["duplicated"])
        self.assertEqual(duplicate.data["movement"]["id"], movement_id)
        self.assertEqual(NuvviPayMovement.objects.filter(company=self.company).count(), 1)

        listed = self.client.get(
            "/api/nuvvipay/movements/?search=Juan&source=nequi",
            HTTP_X_COMPANY_ID=str(self.company.id),
        )
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.data["count"], 1)
        self.assertEqual(listed.data["results"][0]["amount_cop"], 50000)

        context = self.client.get(
            f"/api/nuvvipay/context/?company_id={self.company.id}",
        )
        self.assertEqual(context.data["stats"]["today_count"], 1)
        self.assertEqual(context.data["stats"]["today_total"], 50000)
        self.assertEqual(context.data["stats"]["nequi_today_count"], 1)
        self.assertEqual(context.data["stats"]["active_devices"], 1)

    def test_revoked_device_cannot_report_movements(self):
        claim, _code = self._pair_device()
        device_id = claim["device"]["id"]
        revoke = self.client.post(
            f"/api/nuvvipay/devices/{device_id}/revoke/",
            {},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.id),
        )
        self.assertEqual(revoke.status_code, 200)
        self.assertFalse(revoke.data["is_active"])
        response = self.client.post(
            "/api/nuvvipay/movements/",
            {
                "device_id": device_id,
                "client_event_id": "sms:1",
                "source": "daviplata",
                "kind": "sms",
                "amount_cop": 75000,
            },
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.id),
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "device_not_linked")

    def test_inactive_subscription_blocks_movements(self):
        claim, _code = self._pair_device()
        self.subscription.status = Subscription.Status.INACTIVE
        self.subscription.save(update_fields=["status", "updated_at"])
        response = self.client.get(
            "/api/nuvvipay/movements/",
            HTTP_X_COMPANY_ID=str(self.company.id),
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "subscription_required")


class NuvviPayWebSocketTests(NuvviPayTestMixin, TransactionTestCase):
    def _token(self):
        from rest_framework_simplejwt.tokens import RefreshToken

        return str(RefreshToken.for_user(self.owner).access_token)

    def _pair(self):
        self.client.force_authenticate(self.owner)
        pairing = self.client.post("/api/nuvvipay/pairing/", {}, format="json", HTTP_X_COMPANY_ID=str(self.company.id))
        claim = self.client.post(
            "/api/nuvvipay/app/pairing/claim/",
            {
                "code": pairing.data["code"],
                "device_uid": "ws-device",
                "name": "Android WS",
                "platform": "android",
                "app_version": "1.0.0",
            },
            format="json",
        )
        return claim.data["device"]["id"]

    def test_ws_rejects_missing_token(self):
        async def scenario():
            communicator = WebsocketCommunicator(NuvviPayConsumer.as_asgi(), "/ws/nuvvipay/")
            connected, _code = await communicator.connect()
            self.assertFalse(connected)
            await communicator.disconnect()

        async_to_sync(scenario)()

    def test_ws_requires_active_subscription(self):
        other = User.objects.create_user("inactivo@nuvvipay.test", "ClaveSegura123", full_name="Inactivo")
        tenant, company = make_company(other, "Empresa Inactiva", "900333222")
        make_subscription(tenant, self.plan, covered=False, status_value=Subscription.Status.PENDING)
        from rest_framework_simplejwt.tokens import RefreshToken

        token = str(RefreshToken.for_user(other).access_token)

        async def scenario():
            communicator = WebsocketCommunicator(
                NuvviPayConsumer.as_asgi(),
                f"/ws/nuvvipay/?token={token}&company_id={company.id}",
            )
            connected, _code = await communicator.connect()
            self.assertTrue(connected)
            event = await communicator.receive_json_from()
            self.assertEqual(event["event"], "error")
            self.assertEqual(event["code"], "subscription_required")
            await communicator.disconnect()

        async_to_sync(scenario)()

    def test_ws_device_reports_movement_and_web_client_receives_realtime(self):
        device_id = self._pair()
        token = self._token()

        async def scenario():
            web = WebsocketCommunicator(
                NuvviPayConsumer.as_asgi(),
                f"/ws/nuvvipay/?token={token}&company_id={self.company.id}",
            )
            connected, _ = await web.connect()
            self.assertTrue(connected)
            ready = await web.receive_json_from()
            self.assertEqual(ready["event"], "connection.ready")
            self.assertEqual(ready["company"]["id"], str(self.company.id))

            mobile = WebsocketCommunicator(
                NuvviPayConsumer.as_asgi(),
                f"/ws/nuvvipay/?token={token}&company_id={self.company.id}&device_id={device_id}",
            )
            connected, _ = await mobile.connect()
            self.assertTrue(connected)
            mobile_ready = await mobile.receive_json_from()
            self.assertEqual(mobile_ready["event"], "connection.ready")
            self.assertEqual(mobile_ready["device"]["id"], device_id)

            # El web recibe la actualización de dispositivo conectado.
            device_event = await web.receive_json_from()
            self.assertEqual(device_event["event"], "device.updated")
            self.assertTrue(device_event["device"]["is_online"])

            await mobile.send_json_to({"action": "ping"})
            pong = None
            for _ in range(4):
                message = await mobile.receive_json_from()
                if message.get("event") == "pong":
                    pong = message
                    break
            self.assertIsNotNone(pong)
            self.assertEqual(pong["event"], "pong")

            await mobile.send_json_to(
                {
                    "action": "movement.create",
                    "client_request_id": "local-1",
                    "payload": {
                        "client_event_id": "notification:99",
                        "source": "daviplata",
                        "kind": "notification",
                        "amount_cop": 120500,
                        "sender_name": "María Gómez",
                        "body": "Te enviaron $120.500 de María Gómez",
                        "raw_text": "Daviplata: Te enviaron $120.500 de María Gómez",
                        "confidence": 0.9,
                        "rule": "te_enviaron",
                        "reason": "Ingreso detectado",
                    },
                },
            )

            ack = None
            for _ in range(4):
                message = await mobile.receive_json_from()
                if message.get("event") == "movement.ack":
                    ack = message
                    break
            self.assertIsNotNone(ack)
            self.assertTrue(ack["created"])
            self.assertEqual(ack["movement"]["amount_cop"], 120500)

            realtime = None
            for _ in range(4):
                message = await web.receive_json_from()
                if message.get("event") == "movement.created":
                    realtime = message
                    break
            self.assertIsNotNone(realtime)
            self.assertEqual(realtime["movement"]["source"], "daviplata")
            self.assertEqual(realtime["movement"]["sender_name"], "María Gómez")

            # Idempotencia por client_event_id vía WebSocket
            await mobile.send_json_to(
                {
                    "action": "movement.create",
                    "client_request_id": "local-1",
                    "payload": {
                        "client_event_id": "notification:99",
                        "source": "daviplata",
                        "kind": "notification",
                        "amount_cop": 120500,
                        "sender_name": "María Gómez",
                    },
                },
            )
            duplicated_ack = None
            for _ in range(4):
                message = await mobile.receive_json_from()
                if message.get("event") == "movement.ack":
                    duplicated_ack = message
                    break
            self.assertIsNotNone(duplicated_ack)
            self.assertTrue(duplicated_ack["duplicated"])
            self.assertFalse(duplicated_ack["created"])

            await mobile.disconnect()
            await web.disconnect()

        async_to_sync(scenario)()
        self.assertEqual(NuvviPayMovement.objects.filter(company=self.company).count(), 1)
        self.assertTrue(NuvviPayMovement.objects.filter(company=self.company, amount_cop=120500).exists())



class NuvviPayParsingTests(SimpleTestCase):
    def test_detects_incoming_payments_for_nequi_daviplata_and_bancolombia(self):
        from .parsing import parse_payment_text

        cases = [
            ("Nequi: Recibiste $50.000 de Juan Pérez", "nequi", 50000, "Juan Pérez"),
            ("Daviplata: Te enviaron $120.500 de María Gómez", "daviplata", 120500, "María Gómez"),
            ("Bancolombia: Recibiste una transferencia por $ 300.000 de Pedro Ruiz", "bancolombia", 300000, "Pedro Ruiz"),
            ("Bancolombia informa: se acreditó en tu cuenta $1.250.000 de Sofía Ramírez", "bancolombia", 1250000, "Sofía Ramírez"),
        ]
        for text, source, amount, sender in cases:
            with self.subTest(text=text):
                parsed = parse_payment_text(text)
                self.assertTrue(parsed["is_payment"], parsed)
                self.assertEqual(parsed["source"], source)
                self.assertEqual(parsed["amount_cop"], amount)
                self.assertEqual(parsed["sender_name"], sender)

    def test_rejects_outgoing_otp_and_ambiguous_messages(self):
        from .parsing import parse_payment_text

        self.assertFalse(parse_payment_text("Nequi: Enviaste $20.000 a Ana")["is_payment"])
        self.assertFalse(parse_payment_text("Daviplata: Tu código de verificación es 123456")["is_payment"])
        self.assertFalse(parse_payment_text("Bancolombia: Tu saldo disponible es $100.000")["is_payment"])
        self.assertFalse(parse_payment_text("Hola, nos vemos mañana")["is_payment"])


class NuvviPayShortcutAndApiTests(NuvviPayTestMixin, TransactionTestCase):
    def test_shortcut_token_connection_and_payment_ingestion(self):
        self.client.force_authenticate(self.owner)
        token_res = self.client.post(f"/api/nuvvipay/shortcuts/token/?company_id={self.company.id}")
        self.assertEqual(token_res.status_code, 200, token_res.data)
        token = token_res.data["token"]
        self.assertTrue(token.startswith("nvp_ios_"))
        self.assertIn(token, token_res.data["webhook_url"])
        self.assertIn("type=connection", token_res.data["connection_webhook_url"])
        self.assertIn("source=auto", token_res.data["unified_notification_webhook_url"])
        self.assertIn("source=nequi", token_res.data["notification_webhook_urls"]["nequi"])
        self.assertIn("source=daviplata", token_res.data["notification_webhook_urls"]["daviplata"])
        self.assertIn("source=bancolombia", token_res.data["notification_webhook_urls"]["bancolombia"])
        self.assertIn("type=sms", token_res.data["sms_webhook_url"])
        config = NuvviPayConfig.objects.get(company=self.company)
        self.assertTrue(config.has_shortcut_token)
        self.assertFalse(config.verify_shortcut_token("nvp_ios_incorrecto"))
        self.assertNotIn(token, config.shortcut_token_hash)

        status_res = self.client.get(f"/api/nuvvipay/shortcuts/token/?company_id={self.company.id}")
        self.assertEqual(status_res.status_code, 200)
        self.assertTrue(status_res.data["configured"])
        self.assertNotIn("token", status_res.data)
        self.assertIn("***", status_res.data["token_masked"])

        anon = APIClient()
        connection = anon.post(
            "/api/nuvvipay/shortcuts/ingest/",
            {"type": "connection", "device_name": "iPhone QA", "device_platform": "ios", "app_version": "Atajos iOS"},
            format="json",
            HTTP_X_NUVVIPAY_KEY=token,
        )
        self.assertEqual(connection.status_code, 200, connection.data)
        self.assertEqual(connection.data["event"], "connection.ready")
        self.assertTrue(connection.data["connected"])
        device = NuvviPayDevice.objects.get(pk=connection.data["device"]["id"])
        self.assertEqual(device.platform, NuvviPayDevice.Platform.IOS)
        self.assertEqual(device.name, "iPhone QA")
        self.assertTrue(device.is_active)

        nequi = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={token}",
            {
                "type": "notification",
                "device_name": "iPhone QA",
                "client_event_id": "ios-1",
                "text": "Nequi: Recibiste $50.000 de Juan Pérez",
            },
            format="json",
        )
        self.assertEqual(nequi.status_code, 201, nequi.data)
        self.assertTrue(nequi.data["created"])
        self.assertEqual(nequi.data["movement"]["source"], "nequi")
        self.assertEqual(nequi.data["movement"]["amount_cop"], 50000)
        self.assertEqual(nequi.data["movement"]["sender_name"], "Juan Pérez")

        duplicated = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={token}",
            {
                "type": "notification",
                "device_name": "iPhone QA",
                "client_event_id": "ios-1",
                "text": "Nequi: Recibiste $50.000 de Juan Pérez",
            },
            format="json",
        )
        self.assertEqual(duplicated.status_code, 200, duplicated.data)
        self.assertFalse(duplicated.data["created"])
        self.assertTrue(duplicated.data["duplicated"])

        daviplata = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={token}",
            {
                "type": "sms",
                "device_name": "iPhone QA",
                "client_event_id": "ios-2",
                "text": "Daviplata: Te enviaron $120.500 de María Gómez",
            },
            format="json",
        )
        self.assertEqual(daviplata.status_code, 201, daviplata.data)
        self.assertEqual(daviplata.data["movement"]["source"], "daviplata")
        self.assertEqual(daviplata.data["movement"]["kind"], "sms")
        self.assertEqual(daviplata.data["movement"]["amount_cop"], 120500)

        bancolombia = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={token}",
            {
                "type": "notification",
                "device_name": "iPhone QA",
                "client_event_id": "ios-3",
                "text": "Bancolombia: Recibiste una transferencia por $ 300.000 de Pedro Ruiz",
            },
            format="json",
        )
        self.assertEqual(bancolombia.status_code, 201, bancolombia.data)
        self.assertEqual(bancolombia.data["movement"]["source"], "bancolombia")
        self.assertEqual(bancolombia.data["movement"]["amount_cop"], 300000)

        ignored = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={token}",
            {
                "type": "notification",
                "device_name": "iPhone QA",
                "text": "Nequi: Enviaste $20.000 a Ana",
            },
            format="json",
        )
        self.assertEqual(ignored.status_code, 200, ignored.data)
        self.assertTrue(ignored.data["ignored"])
        self.assertFalse(ignored.data["created"])

        invalid = anon.post(
            "/api/nuvvipay/shortcuts/ingest/",
            {"type": "connection", "device_name": "iPhone QA"},
            format="json",
            HTTP_X_NUVVIPAY_KEY="nvp_ios_invalido",
        )
        self.assertEqual(invalid.status_code, 401)

        revoked = self.client.delete(f"/api/nuvvipay/shortcuts/token/?company_id={self.company.id}")
        self.assertEqual(revoked.status_code, 200)
        self.assertFalse(revoked.data["configured"])
        after_revoke = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={token}",
            {"type": "connection", "device_name": "iPhone QA"},
            format="json",
        )
        self.assertEqual(after_revoke.status_code, 401)

    def test_shortcut_ingest_tolerates_ios_shortcuts_quirks_and_reports_keys(self):
        import json as _json

        self.client.force_authenticate(self.owner)
        token_res = self.client.post(f"/api/nuvvipay/shortcuts/token/?company_id={self.company.id}")
        self.assertEqual(token_res.status_code, 200, token_res.data)
        token = token_res.data["token"]
        anon = APIClient()

        # Claves autocapitalizadas, con espacios o comillas, y enum con mayúsculas/espacios.
        quirky = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={token}",
            {"Type ": " Connection ", '"Device_name"': " iPhone Caja "},
            format="json",
        )
        self.assertEqual(quirky.status_code, 200, quirky.data)
        self.assertEqual(quirky.data["event"], "connection.ready")
        self.assertTrue(quirky.data["connected"])
        self.assertEqual(quirky.data["device"]["name"], "iPhone Caja")

        # JSON enviado como text/plain (modo Archivo en Atajos).
        plain = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={token}",
            data=_json.dumps({"type": "connection", "device_name": "iPhone Archivo"}),
            content_type="text/plain",
        )
        self.assertEqual(plain.status_code, 200, plain.data)
        self.assertEqual(plain.data["event"], "connection.ready")
        self.assertEqual(plain.data["device"]["name"], "iPhone Archivo")

        # JSON doblemente codificado como string.
        double_encoded = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={token}",
            data=_json.dumps(_json.dumps({"type": "connection", "device_name": "iPhone String"})),
            content_type="application/json",
        )
        self.assertEqual(double_encoded.status_code, 200, double_encoded.data)
        self.assertEqual(double_encoded.data["event"], "connection.ready")
        self.assertEqual(double_encoded.data["device"]["name"], "iPhone String")

        # Metadatos de conexión por query string cuando el cuerpo viene vacío.
        query_conn = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={token}&type=connection&device_name=iPhone%20Query",
            {},
            format="json",
        )
        self.assertEqual(query_conn.status_code, 200, query_conn.data)
        self.assertEqual(query_conn.data["event"], "connection.ready")
        self.assertEqual(query_conn.data["device"]["name"], "iPhone Query")

        # type=connection sin device_name usa el nombre por defecto de iPhone Atajos.
        no_name = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={token}",
            {"type": "connection"},
            format="json",
        )
        self.assertEqual(no_name.status_code, 200, no_name.data)
        self.assertEqual(no_name.data["event"], "connection.ready")
        self.assertEqual(no_name.data["device"]["name"], "iPhone · Atajos")

        # Variables opcionales en null en notificaciones de Atajos.
        null_optionals = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={token}",
            {
                "type": "notification",
                "device_name": "iPhone Caja",
                "source": "Nequi",
                "title": None,
                "sender": None,
                "text": "Recibiste $25.000 de Carlos Ruiz",
            },
            format="json",
        )
        self.assertEqual(null_optionals.status_code, 201, null_optionals.data)
        self.assertEqual(null_optionals.data["movement"]["source"], "nequi")
        self.assertEqual(null_optionals.data["movement"]["amount_cop"], 25000)

        # Cuerpo en texto plano directo (Solicitar cuerpo → Archivo → Notificación → Cuerpo).
        raw_text_notif = anon.post(
            token_res.data["notification_webhook_urls"]["daviplata"],
            data="Te enviaron $40.000 de Laura Gómez",
            content_type="text/plain",
        )
        self.assertEqual(raw_text_notif.status_code, 201, raw_text_notif.data)
        self.assertEqual(raw_text_notif.data["movement"]["source"], "daviplata")
        self.assertEqual(raw_text_notif.data["movement"]["amount_cop"], 40000)
        self.assertEqual(raw_text_notif.data["movement"]["sender_name"], "Laura Gómez")
        self.assertEqual(raw_text_notif.data["device"]["name"], "iPhone Caja")

        # Cuerpo en texto plano directo para SMS (Entrada de atajo).
        raw_text_sms = anon.post(
            token_res.data["sms_webhook_url"],
            data="Bancolombia: Recibiste una transferencia por $85.000 de Pedro Ruiz",
            content_type="text/plain",
        )
        self.assertEqual(raw_text_sms.status_code, 201, raw_text_sms.data)
        self.assertEqual(raw_text_sms.data["movement"]["source"], "bancolombia")
        self.assertEqual(raw_text_sms.data["movement"]["kind"], "sms")
        self.assertEqual(raw_text_sms.data["movement"]["amount_cop"], 85000)

        # Una sola automatización con «type: notificacion» y «source: Notificación → App» real de iOS.
        unified_cases = [
            ("Nequi Colombia", "Recibiste $32.000 de Marta Díaz", "nequi", 32000),
            ("Mi Bancolombia", "Recibiste una transferencia por $150.000 de Luis Gil", "bancolombia", 150000),
            ("DaviPlata", "Te enviaron $48.500 de Sofía Mora", "daviplata", 48500),
            ("com.nequi.MobileApp", "Recibiste $15.000 de Andrés Soto", "nequi", 15000),
            ("App Desconocida", "Bancolombia: Recibiste una transferencia por $60.000 de Leo Paz", "bancolombia", 60000),
            ("", "Daviplata: Te enviaron $22.000 de Eva Cruz", "daviplata", 22000),
        ]
        for idx, (app_label, msg, expected_source, expected_amount) in enumerate(unified_cases, start=1):
            with self.subTest(app_label=app_label):
                resp = anon.post(
                    f"/api/nuvvipay/shortcuts/ingest/?token={token}",
                    {
                        "type": "notificacion",
                        "device_name": "Iphone Alejo",
                        "client_event_id": f"unified-{idx}",
                        "source": app_label,
                        "title": "",
                        "text": msg,
                        "sender": "",
                    },
                    format="json",
                )
                self.assertEqual(resp.status_code, 201, resp.data)
                self.assertEqual(resp.data["movement"]["source"], expected_source)
                self.assertEqual(resp.data["movement"]["amount_cop"], expected_amount)
                self.assertEqual(resp.data["device"]["name"], "Iphone Alejo")

        # Cuerpo JSON malformado con Content-Type application/json sigue devolviendo 400.
        malformed = anon.post(
            token_res.data["notification_webhook_urls"]["nequi"],
            data='{"text": "sin cerrar',
            content_type="application/json",
        )
        self.assertEqual(malformed.status_code, 400)

        # Cuerpo vacío sigue fallando con 400 pero explica conexión y texto claramente.
        empty = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={token}",
            {},
            format="json",
        )
        self.assertEqual(empty.status_code, 400, empty.data)
        self.assertIn("non_field_errors", empty.data)
        self.assertIn("connection", empty.data["non_field_errors"][0])
        self.assertIn("text", empty.data["non_field_errors"][0])
        self.assertEqual(empty.data["received_keys"], [])
        self.assertEqual(empty.data["expected_connection"]["type"], "connection")

        # Claves desconocidas se reportan para diagnóstico sin exponer token ni valores.
        unknown = anon.post(
            "/api/nuvvipay/shortcuts/ingest/",
            {"token": token, "Foo": "valor-secreto"},
            format="json",
        )
        self.assertEqual(unknown.status_code, 400, unknown.data)
        self.assertEqual(unknown.data["received_keys"], ["foo"])
        self.assertNotIn("token", unknown.data["received_keys"])
        self.assertNotIn(token, str(unknown.data))
        self.assertNotIn("valor-secreto", str(unknown.data))

    def test_public_api_v1_events_movements_devices_and_status(self):
        from apps.api_keys.models import ApiKey

        public_key = ApiKey.generate_public_key()
        raw_secret, prefix, last4, hashed = ApiKey.generate_secret_bundle()
        ApiKey.objects.create(
            tenant=self.tenant,
            company=self.company,
            name="ERP Externo",
            public_key=public_key,
            key_prefix=prefix,
            secret_last4=last4,
            hashed_key=hashed,
            status=ApiKey.Status.ACTIVE,
            is_active=True,
        )
        headers = {"HTTP_X_API_PUBLIC_KEY": public_key, "HTTP_X_API_SECRET_KEY": raw_secret}
        api = APIClient()

        connection = api.post(
            "/api/v1/nuvvipay/events/",
            {
                "type": "connection",
                "device_uid": "erp-webhook-1",
                "device_name": "ERP Webhook",
                "device_platform": "unknown",
            },
            format="json",
            **headers,
        )
        self.assertEqual(connection.status_code, 200, connection.data)
        self.assertEqual(connection.data["event"], "connection.ready")

        structured = api.post(
            "/api/v1/nuvvipay/events/",
            {
                "type": "event",
                "device_uid": "erp-webhook-1",
                "device_name": "ERP Webhook",
                "device_platform": "unknown",
                "client_event_id": "erp-evt-1",
                "source": "bancolombia",
                "amount_cop": 99000,
                "sender_name": "Cliente ERP",
                "title": "Transferencia Bancolombia",
            },
            format="json",
            **headers,
        )
        self.assertEqual(structured.status_code, 201, structured.data)
        self.assertEqual(structured.data["movement"]["source"], "bancolombia")
        self.assertEqual(structured.data["movement"]["amount_cop"], 99000)

        text_event = api.post(
            "/api/v1/nuvvipay/events/",
            {
                "type": "notification",
                "device_uid": "erp-webhook-1",
                "device_name": "ERP Webhook",
                "device_platform": "unknown",
                "client_event_id": "erp-evt-2",
                "text": "Nequi: Recibiste $10.000 de Luis Torres",
            },
            format="json",
            **headers,
        )
        self.assertEqual(text_event.status_code, 201, text_event.data)
        self.assertEqual(text_event.data["movement"]["source"], "nequi")

        movements = api.get("/api/v1/nuvvipay/movements/?source=bancolombia", **headers)
        self.assertEqual(movements.status_code, 200, movements.data)
        self.assertEqual(movements.data["count"], 1)
        self.assertEqual(movements.data["results"][0]["amount_cop"], 99000)

        devices = api.get("/api/v1/nuvvipay/devices/", **headers)
        self.assertEqual(devices.status_code, 200, devices.data)
        self.assertEqual(devices.data["results"][0]["device_uid"], "erp-webhook-1")

        status_res = api.get("/api/v1/nuvvipay/status/", **headers)
        self.assertEqual(status_res.status_code, 200, status_res.data)
        self.assertTrue(status_res.data["subscription_active"])
        self.assertIn("nuvvipay.movement.created", status_res.data["events_out"])
        self.assertEqual(status_res.data["stats"]["bancolombia_today_count"], 1)


class NuvviPayVoiceTests(NuvviPayTestMixin, TransactionTestCase):
    def test_spanish_amount_words_and_announcement_text(self):
        from .voice import build_payment_announcement_text, format_cop_spoken

        self.assertEqual(format_cop_spoken(1), "un peso")
        self.assertEqual(format_cop_spoken(80), "ochenta pesos")
        self.assertEqual(format_cop_spoken(10000), "diez mil pesos")
        self.assertEqual(format_cop_spoken(20000), "veinte mil pesos")
        self.assertEqual(format_cop_spoken(45000), "cuarenta y cinco mil pesos")
        self.assertEqual(format_cop_spoken(120500), "ciento veinte mil quinientos pesos")
        self.assertEqual(format_cop_spoken(1000000), "un millón de pesos")
        self.assertEqual(format_cop_spoken(2000000), "dos millones de pesos")
        self.assertEqual(format_cop_spoken(1500000), "un millón quinientos mil pesos")

        phrase = build_payment_announcement_text(
            amount_cop=45000,
            device_name="iPhone Alejo",
            source="daviplata",
        )
        self.assertEqual(
            phrase,
            "Recibiste desde el dispositivo iPhone Alejo, cuarenta y cinco mil pesos, por Daviplata.",
        )

    def test_voice_endpoints_scope_company_and_return_mp3(self):
        from unittest.mock import patch

        device = NuvviPayDevice.objects.create(
            tenant=self.tenant,
            company=self.company,
            device_uid="iphone-alejo",
            name="iPhone Alejo",
            platform=NuvviPayDevice.Platform.IOS,
        )
        movement = NuvviPayMovement.objects.create(
            tenant=self.tenant,
            company=self.company,
            device=device,
            idempotency_key="voice-test-idem-1",
            client_event_id="voice-evt-1",
            source="daviplata",
            kind="notification",
            amount_cop=10000,
            received_at=timezone.now(),
        )

        # Otro usuario no puede sintetizar audio de una empresa ajena.
        other = User.objects.create_user("otrovoz@nuvvipay.test", "ClaveSegura123", full_name="Otro Voz")
        _other_tenant, other_company = make_company(other, "Empresa Ajena Voz", "900888777")
        make_subscription(_other_tenant, self.plan)
        self.client.force_authenticate(other)
        with patch("apps.nuvvipay.views.synthesize_speech_mp3", return_value=b"ID3fake-mp3"):
            denied = self.client.get(
                f"/api/nuvvipay/movements/{movement.id}/voice/?company_id={other_company.id}",
            )
        self.assertEqual(denied.status_code, 404)

        self.client.force_authenticate(self.owner)
        with patch("apps.nuvvipay.views.synthesize_speech_mp3", return_value=b"ID3fake-mp3") as mock_tts:
            resp = self.client.get(
                f"/api/nuvvipay/movements/{movement.id}/voice/?company_id={self.company.id}&voice=es-CO-SalomeNeural",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "audio/mpeg")
        self.assertEqual(resp["Cache-Control"], "private, max-age=1800")
        self.assertEqual(resp.content, b"ID3fake-mp3")
        self.assertIn("diez mil pesos", mock_tts.call_args[0][0])
        self.assertIn("iPhone Alejo", mock_tts.call_args[0][0])

        with patch("apps.nuvvipay.views.synthesize_speech_mp3", return_value=b"ID3preview-mp3") as mock_preview:
            preview = self.client.get(
                f"/api/nuvvipay/voice/preview/?company_id={self.company.id}&amount_cop=80&source=Nequi%20Colombia&device_name=iPhone%20Caja",
            )
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview["Content-Type"], "audio/mpeg")
        self.assertIn("ochenta pesos", mock_preview.call_args[0][0])
        self.assertIn("Nequi", mock_preview.call_args[0][0])

        options = self.client.get(f"/api/nuvvipay/voice/options/?company_id={self.company.id}")
        self.assertEqual(options.status_code, 200)
        self.assertEqual(options.data["default_voice"], "es-CO-SalomeNeural")
        self.assertGreaterEqual(len(options.data["voices"]), 2)

    def test_voice_cache_uses_30_minute_ephemeral_ttl(self):
        from unittest.mock import patch

        from . import voice as voice_module

        self.assertEqual(voice_module.VOICE_CACHE_TTL_SECONDS, 1800)
        with (
            patch.object(voice_module.cache, "get", return_value=None),
            patch.object(voice_module.cache, "set") as mock_set,
            patch.object(voice_module, "_run_coroutine", return_value=b"ID3ephemeral"),
        ):
            audio = voice_module.synthesize_speech_mp3(
                "Recibiste desde el dispositivo iPhone Caja, ochenta pesos, por Nequi.",
            )
        self.assertEqual(audio, b"ID3ephemeral")
        self.assertEqual(mock_set.call_args.kwargs.get("timeout"), 1800)

    def test_config_persists_voice_id_and_rejects_unknown_voice(self):
        self.client.force_authenticate(self.owner)
        ok = self.client.patch(
            "/api/nuvvipay/config/",
            {"voice_id": "es-CO-GonzaloNeural"},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.id),
        )
        self.assertEqual(ok.status_code, 200, ok.data)
        self.assertEqual(ok.data["voice_id"], "es-CO-GonzaloNeural")
        self.assertEqual(NuvviPayConfig.objects.get(company=self.company).voice_id, "es-CO-GonzaloNeural")

        bad = self.client.patch(
            "/api/nuvvipay/config/",
            {"voice_id": "voz-inexistente"},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.id),
        )
        self.assertEqual(bad.status_code, 400)

    def test_v1_voice_endpoints_and_apikey_websocket_realtime_audio(self):
        from unittest.mock import patch

        from apps.api_keys.models import ApiKey

        public_key = ApiKey.generate_public_key()
        raw_secret, prefix, last4, hashed = ApiKey.generate_secret_bundle()
        ApiKey.objects.create(
            tenant=self.tenant,
            company=self.company,
            name="Soundbox Externa",
            public_key=public_key,
            key_prefix=prefix,
            secret_last4=last4,
            hashed_key=hashed,
            status=ApiKey.Status.ACTIVE,
            is_active=True,
        )
        headers = {"HTTP_X_API_PUBLIC_KEY": public_key, "HTTP_X_API_SECRET_KEY": raw_secret}
        self.client.force_authenticate(self.owner)
        self.client.patch(
            "/api/nuvvipay/config/",
            {"voice_id": "es-CO-GonzaloNeural"},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.id),
        )

        # Rechaza clave inválida en WSS
        async def bad_ws():
            comm = WebsocketCommunicator(
                NuvviPayConsumer.as_asgi(),
                f"/ws/nuvvipay/?api_public_key={public_key}&api_secret_key=secreto_malo",
            )
            connected, _code = await comm.connect()
            self.assertFalse(connected)
            await comm.disconnect()

        async_to_sync(bad_ws)()

        # API Key válida recibe connection.ready y movement.created con metadatos de voz
        api = APIClient()

        async def scenario():
            comm = WebsocketCommunicator(
                NuvviPayConsumer.as_asgi(),
                f"/ws/nuvvipay/?api_public_key={public_key}&api_secret_key={raw_secret}",
            )
            connected, _ = await comm.connect()
            self.assertTrue(connected)
            ready = await comm.receive_json_from()
            self.assertEqual(ready["event"], "connection.ready")
            self.assertEqual(ready["auth_type"], "api_key")
            self.assertEqual(ready["voice_id"], "es-CO-GonzaloNeural")
            self.assertEqual(ready["voice_ttl_seconds"], 1800)

            created = await sync_to_async_post(
                api,
                "/api/v1/nuvvipay/events/",
                {
                    "type": "notification",
                    "device_name": "iPhone Alejo",
                    "client_event_id": "ws-voice-1",
                    "text": "Daviplata: Recibiste $20.000 de Ana Torres",
                },
                headers,
            )
            self.assertEqual(created.status_code, 201, created.data)
            movement_id = created.data["movement"]["id"]
            self.assertEqual(created.data["movement"]["voice_id"], "es-CO-GonzaloNeural")
            self.assertIn("veinte mil pesos", created.data["movement"]["voice_text"])
            self.assertEqual(created.data["movement"]["voice_ttl_seconds"], 1800)

            evt = None
            for _ in range(4):
                msg = await comm.receive_json_from()
                if msg.get("event") == "movement.created":
                    evt = msg
                    break
            self.assertIsNotNone(evt)
            self.assertEqual(evt["event"], "movement.created")
            self.assertEqual(evt["movement"]["id"], movement_id)
            self.assertIn("Daviplata", evt["movement"]["voice_text"])
            self.assertIn(f"/api/v1/nuvvipay/movements/{movement_id}/voice/", evt["movement"]["voice_url"])
            await comm.disconnect()
            return movement_id

        from asgiref.sync import sync_to_async as _s2a

        sync_to_async_post = _s2a(
            lambda client, url, data, hdrs: client.post(url, data, format="json", **hdrs)
        )
        movement_id = async_to_sync(scenario)()

        with patch("apps.nuvvipay.v1_views.synthesize_speech_mp3", return_value=b"ID3v1-mp3") as mock_v1:
            audio = api.get(f"/api/v1/nuvvipay/movements/{movement_id}/voice/", **headers)
        self.assertEqual(audio.status_code, 200)
        self.assertEqual(audio["Content-Type"], "audio/mpeg")
        self.assertEqual(audio["X-NuvviPay-Voice"], "es-CO-GonzaloNeural")
        self.assertEqual(audio["X-NuvviPay-TTL-Seconds"], "1800")
        self.assertEqual(audio.content, b"ID3v1-mp3")
        self.assertEqual(mock_v1.call_args.kwargs["voice"], "es-CO-GonzaloNeural")

        opts = api.get("/api/v1/nuvvipay/voice/options/", **headers)
        self.assertEqual(opts.status_code, 200)
        self.assertEqual(opts.data["selected_voice"], "es-CO-GonzaloNeural")
        genders = {v["gender"] for v in opts.data["voices"]}
        self.assertEqual(genders, {"female", "male"})
        self.assertGreaterEqual(len(opts.data["voices"]), 10)

        unauthorized = APIClient().get("/api/v1/nuvvipay/status/")
        self.assertEqual(unauthorized.status_code, 401)

    def test_movement_broadcast_dispatches_nuvvipay_webhook(self):
        from unittest.mock import patch
        from .services import auto_link_device, broadcast_movement, create_movement

        device = auto_link_device(
            self.owner,
            self.company,
            self.tenant,
            device_uid="webhook-device",
            name="Webhook Device",
            platform="android",
        )
        movement, _created = create_movement(
            self.company,
            self.tenant,
            device,
            {
                "client_event_id": "wh-1",
                "source": "nequi",
                "kind": "notification",
                "amount_cop": 45000,
                "sender_name": "Cliente",
            },
        )
        with patch("apps.api_keys.webhook_service.dispatch_webhook_event") as dispatch:
            broadcast_movement(movement)
        dispatch.assert_called_once()
        args, kwargs = dispatch.call_args
        self.assertEqual(args[0].id, self.company.id)
        self.assertEqual(args[1], "nuvvipay.movement.created")
        self.assertEqual(args[2]["amount_cop"], 45000)


class NuvviPayPlanLimitsAndIsolationTests(TransactionTestCase):
    def test_nuvvipay_only_plan_enforces_limits_features_and_portal_flag(self):
        plan = Plan.objects.create(
            code="pay-inicial-limits",
            name="PAY INICIAL",
            plan_type=Plan.PlanType.NUVVIPAY,
            monthly_price="20000.00",
            yearly_price="200000.00",
            max_devices=1,
            max_notifications_per_month=2,
            max_users=1,
            has_api_access=False,
            has_voice_alerts=False,
            has_ios_shortcuts=True,
            catalog_status=Plan.CatalogStatus.PUBLISHED,
            visibility=Plan.Visibility.PUBLIC,
            is_active=True,
        )
        owner = User.objects.create_user("payonly@nuvvipay.test", "ClaveSegura123", full_name="Cliente Pay")
        tenant, company = make_company(owner, "Empresa Solo Pay", "900111222")
        sub = make_subscription(tenant, plan)
        self.assertTrue(sub.permissions_snapshot["nuvvipay_only"])
        self.assertEqual(sub.limits_snapshot["nuvvipay"]["max_devices"], 1)
        self.assertEqual(sub.limits_snapshot["nuvvipay"]["max_notifications_per_month"], 2)

        client = APIClient()
        client.force_authenticate(owner)

        # portal-context expone is_nuvvipay_only=True para restringir el menú lateral
        portal = client.get(f"/api/auth/portal-context/?company_id={company.id}")
        self.assertEqual(portal.status_code, 200, portal.data)
        self.assertEqual(portal.data["subscription"]["plan_type"], "nuvvipay")
        self.assertTrue(portal.data["subscription"]["is_nuvvipay_only"])

        # Token iOS permitido porque has_ios_shortcuts=True
        tok = client.post(f"/api/nuvvipay/shortcuts/token/?company_id={company.id}")
        self.assertEqual(tok.status_code, 200, tok.data)
        raw_token = tok.data["token"]

        anon = APIClient()
        # Primer dispositivo permitido
        d1 = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={raw_token}",
            {"type": "connection", "device_name": "iPhone 1"},
            format="json",
        )
        self.assertEqual(d1.status_code, 200, d1.data)

        # Reconectar el mismo dispositivo permitido (no consume otro cupo)
        d1_again = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={raw_token}",
            {"type": "connection", "device_name": "iPhone 1"},
            format="json",
        )
        self.assertEqual(d1_again.status_code, 200, d1_again.data)

        # Segundo dispositivo distinto bloqueado por max_devices=1
        d2 = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={raw_token}",
            {"type": "connection", "device_name": "iPhone 2"},
            format="json",
        )
        self.assertEqual(d2.status_code, 403, d2.data)
        self.assertEqual(d2.data["code"], "device_limit_reached")

        # 2 notificaciones permitidas, duplicado permitido, 3ra nueva bloqueada
        m1 = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={raw_token}",
            {"type": "notification", "device_name": "iPhone 1", "client_event_id": "lim-1", "text": "Nequi: Recibiste $10.000 de Ana"},
            format="json",
        )
        self.assertEqual(m1.status_code, 201, m1.data)
        m1_dup = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={raw_token}",
            {"type": "notification", "device_name": "iPhone 1", "client_event_id": "lim-1", "text": "Nequi: Recibiste $10.000 de Ana"},
            format="json",
        )
        self.assertEqual(m1_dup.status_code, 200, m1_dup.data)
        self.assertTrue(m1_dup.data["duplicated"])

        m2 = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={raw_token}",
            {"type": "notification", "device_name": "iPhone 1", "client_event_id": "lim-2", "text": "Daviplata: Recibiste $20.000 de Luis"},
            format="json",
        )
        self.assertEqual(m2.status_code, 201, m2.data)

        m3 = anon.post(
            f"/api/nuvvipay/shortcuts/ingest/?token={raw_token}",
            {"type": "notification", "device_name": "iPhone 1", "client_event_id": "lim-3", "text": "Bancolombia: Recibiste $30.000 de Sofi"},
            format="json",
        )
        self.assertEqual(m3.status_code, 403, m3.data)
        self.assertEqual(m3.data["code"], "notification_limit_reached")

        # Voz neuronal bloqueada porque has_voice_alerts=False
        movement_id = m1.data["movement"]["id"]
        voice_res = client.get(f"/api/nuvvipay/movements/{movement_id}/voice/?company_id={company.id}")
        self.assertEqual(voice_res.status_code, 403, voice_res.data)
        self.assertEqual(voice_res.data["code"], "feature_not_included")

        # API v1 bloqueada porque has_api_access=False
        from apps.api_keys.models import ApiKey

        pub = ApiKey.generate_public_key()
        sec, pref, l4, hsh = ApiKey.generate_secret_bundle()
        ApiKey.objects.create(
            tenant=tenant, company=company, name="Blocked API",
            public_key=pub, key_prefix=pref, secret_last4=l4, hashed_key=hsh,
            status=ApiKey.Status.ACTIVE, is_active=True,
        )
        api_res = anon.post(
            "/api/v1/nuvvipay/events/",
            {"type": "connection", "device_name": "ERP"},
            format="json",
            HTTP_X_API_PUBLIC_KEY=pub,
            HTTP_X_API_SECRET_KEY=sec,
        )
        self.assertEqual(api_res.status_code, 403, api_res.data)
        self.assertEqual(api_res.data["code"], "feature_not_included")

        # Resumen de contexto muestra consumo vs límite real
        ctx = client.get(f"/api/nuvvipay/context/?company_id={company.id}")
        self.assertEqual(ctx.status_code, 200)
        self.assertTrue(ctx.data["subscription"]["is_nuvvipay_only"])
        self.assertEqual(ctx.data["subscription"]["limits"]["used_devices"], 1)
        self.assertEqual(ctx.data["subscription"]["limits"]["max_devices"], 1)
        self.assertEqual(ctx.data["subscription"]["limits"]["used_notifications_month"], 2)
        self.assertEqual(ctx.data["subscription"]["limits"]["max_notifications_per_month"], 2)
