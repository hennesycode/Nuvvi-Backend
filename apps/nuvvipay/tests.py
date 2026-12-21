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


