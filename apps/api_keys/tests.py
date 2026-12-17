from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.companies.models import Company
from apps.tenants.models import Tenant, TenantUser

from .models import ApiKey

User = get_user_model()


class ApiKeyEndpointsTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Empresa API", nit="900888777")
        self.company = Company.objects.create(
            tenant=self.tenant,
            legal_name="Empresa API SAS",
            nit=self.tenant.nit,
            email="api-test@example.com",
            owner_first_name="Admin",
            owner_last_name="Principal",
            country_id="CO",
            city_id="BOG",
            address="Calle 10",
            mobile="3001112233",
        )
        self.owner = User.objects.create_user(
            email="owner-api@example.com",
            password="test-password",
            full_name="Owner API",
        )
        TenantUser.objects.create(
            tenant=self.tenant,
            user=self.owner,
            role=TenantUser.Role.OWNER,
        )
        self.staff = User.objects.create_user(
            email="staff-api@example.com",
            password="test-password",
            full_name="Staff User",
        )
        TenantUser.objects.create(
            tenant=self.tenant,
            user=self.staff,
            role=TenantUser.Role.SELLER,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.owner)

    def test_create_list_toggle_revoke_regenerate_and_delete_flow(self):
        # 1. Crear API Key devuelve public_key y secret_key una única vez
        res = self.client.post(
            f"/api/api-keys/?company_id={self.company.pk}",
            {"name": "ERP Principal"},
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        data = res.json()
        self.assertEqual(data["name"], "ERP Principal")
        self.assertTrue(data["public_key"].startswith("nvv_pub_"))
        self.assertTrue(data["secret_key"].startswith("nvv_sec_"))
        self.assertIsNone(data["expires_at"])
        self.assertTrue(data["is_active"])
        self.assertEqual(data["status"], "active")
        raw_secret = data["secret_key"]
        key_id = data["id"]

        key_obj = ApiKey.objects.get(pk=key_id)
        self.assertTrue(key_obj.verify_secret(raw_secret))

        # 2. Listar nunca expone el secret_key en texto plano
        list_res = self.client.get(f"/api/api-keys/?company_id={self.company.pk}")
        self.assertEqual(list_res.status_code, 200)
        listed = list_res.json()["results"][0]
        self.assertNotIn("secret_key", listed)
        self.assertIn("•", listed["secret_masked"])

        # 3. Toggle desactiva y activa rápidamente
        t1 = self.client.post(f"/api/api-keys/{key_id}/toggle/?company_id={self.company.pk}")
        self.assertEqual(t1.status_code, 200)
        self.assertFalse(t1.json()["is_active"])
        self.assertEqual(t1.json()["status"], "inactive")
        key_obj.refresh_from_db()
        self.assertFalse(key_obj.verify_secret(raw_secret))

        t2 = self.client.post(f"/api/api-keys/{key_id}/toggle/?company_id={self.company.pk}")
        self.assertEqual(t2.status_code, 200)
        self.assertTrue(t2.json()["is_active"])
        self.assertEqual(t2.json()["status"], "active")

        # 4. Revocar impide toggle y marca revocada
        rev = self.client.post(f"/api/api-keys/{key_id}/revoke/?company_id={self.company.pk}")
        self.assertEqual(rev.status_code, 200)
        self.assertEqual(rev.json()["status"], "revoked")
        self.assertFalse(rev.json()["is_active"])

        t_rev = self.client.post(f"/api/api-keys/{key_id}/toggle/?company_id={self.company.pk}")
        self.assertEqual(t_rev.status_code, 409)

        # 5. Regenerar / restablecer genera una nueva clave secreta y reactiva
        reg = self.client.post(f"/api/api-keys/{key_id}/regenerate/?company_id={self.company.pk}")
        self.assertEqual(reg.status_code, 200)
        new_secret = reg.json()["secret_key"]
        self.assertNotEqual(new_secret, raw_secret)
        self.assertEqual(reg.json()["status"], "active")
        self.assertTrue(reg.json()["is_active"])
        self.assertIsNotNone(reg.json()["regenerated_at"])
        key_obj.refresh_from_db()
        self.assertFalse(key_obj.verify_secret(raw_secret))
        self.assertTrue(key_obj.verify_secret(new_secret))

        # 6. Eliminar borra el registro
        del_res = self.client.delete(f"/api/api-keys/{key_id}/?company_id={self.company.pk}")
        self.assertEqual(del_res.status_code, 204)
        self.assertFalse(ApiKey.objects.filter(pk=key_id).exists())

    def test_non_admin_user_cannot_manage_api_keys(self):
        self.client.force_authenticate(user=self.staff)
        res = self.client.get(f"/api/api-keys/?company_id={self.company.pk}")
        self.assertEqual(res.status_code, 403)
        res_post = self.client.post(
            f"/api/api-keys/?company_id={self.company.pk}",
            {"name": "No autorizado"},
            format="json",
        )
        self.assertEqual(res_post.status_code, 403)

    def test_webhook_crud_signing_and_test_delivery(self):
        from unittest.mock import MagicMock, patch
        from .models import WebhookEndpoint
        from .webhook_service import sign_webhook_payload

        # Rechaza HTTP externo inseguro o IPs privadas (SSRF)
        bad = self.client.post(
            f"/api/api-keys/webhooks/?company_id={self.company.pk}",
            {"name": "Webhook Inseguro", "url": "http://169.254.169.254/latest", "events": ["*"]},
            format="json",
        )
        self.assertEqual(bad.status_code, 400)

        # Crear Webhook válido devuelve signing_secret una única vez
        res = self.client.post(
            f"/api/api-keys/webhooks/?company_id={self.company.pk}",
            {
                "name": "ERP Tiempo Real",
                "url": "https://erp.ejemplo.com/webhooks/nuvvi",
                "events": ["invoice.validated", "quota.exhausted"],
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        data = res.json()
        self.assertTrue(data["signing_secret"].startswith("whsec_"))
        wh_id = data["id"]
        raw_secret = data["signing_secret"]

        # Listar nunca expone signing_secret
        listed = self.client.get(f"/api/api-keys/webhooks/?company_id={self.company.pk}").json()["results"][0]
        self.assertNotIn("signing_secret", listed)
        self.assertIn("•", listed["signing_secret_masked"])

        # Probar envío firma con HMAC-SHA256 y registra WebhookDelivery
        fake_resp = MagicMock()
        fake_resp.getcode.return_value = 200
        fake_resp.read.return_value = b'{"ok":true}'
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        with patch("apps.api_keys.webhook_service.urllib.request.urlopen", return_value=fake_resp) as mock_open:
            test_res = self.client.post(f"/api/api-keys/webhooks/{wh_id}/test/?company_id={self.company.pk}")
            self.assertEqual(test_res.status_code, 200)
            delivery = test_res.json()["delivery"]
            self.assertEqual(delivery["status"], "delivered")
            self.assertEqual(delivery["http_status"], 200)

            req_obj = mock_open.call_args[0][0]
            sig_header = req_obj.get_header("X-nuvvi-signature")
            ts_header = req_obj.get_header("X-nuvvi-timestamp")
            expected_sig = sign_webhook_payload(raw_secret, req_obj.data, ts_header)
            self.assertEqual(sig_header, expected_sig)

        # Historial de entregas
        hist = self.client.get(f"/api/api-keys/webhooks/{wh_id}/deliveries/?company_id={self.company.pk}")
        self.assertEqual(hist.status_code, 200)
        self.assertEqual(len(hist.json()["results"]), 1)

        # Toggle, revocar, regenerar y eliminar
        t = self.client.post(f"/api/api-keys/webhooks/{wh_id}/toggle/?company_id={self.company.pk}")
        self.assertEqual(t.status_code, 200)
        self.assertFalse(t.json()["is_active"])

        rev = self.client.post(f"/api/api-keys/webhooks/{wh_id}/revoke/?company_id={self.company.pk}")
        self.assertEqual(rev.status_code, 200)
        self.assertEqual(rev.json()["status"], "revoked")

        reg = self.client.post(f"/api/api-keys/webhooks/{wh_id}/regenerate/?company_id={self.company.pk}")
        self.assertEqual(reg.status_code, 200)
        self.assertNotEqual(reg.json()["signing_secret"], raw_secret)
        self.assertTrue(reg.json()["is_active"])

        d = self.client.delete(f"/api/api-keys/webhooks/{wh_id}/?company_id={self.company.pk}")
        self.assertEqual(d.status_code, 204)
        self.assertFalse(WebhookEndpoint.objects.filter(pk=wh_id).exists())

    def test_v1_public_api_auth_catalogs_customers_products_invoices_notes_radian(self):
        from apps.inventory.models import InventoryUnit

        InventoryUnit.objects.create(
            company=self.company,
            code="NIU",
            name="Unidad",
            matias_unit_id="70",
            is_active=True,
        )

        # Generar par Public + Secret
        res = self.client.post(
            f"/api/api-keys/?company_id={self.company.pk}",
            {"name": "Integración Externa V1"},
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        pub = res.json()["public_key"]
        sec = res.json()["secret_key"]

        ext = APIClient()
        # Sin credenciales -> 401/403
        unauth = ext.get("/api/v1/catalogs/")
        self.assertIn(unauth.status_code, (401, 403))

        # Con credenciales inválidas -> 401/403
        bad = ext.get("/api/v1/catalogs/", HTTP_X_API_PUBLIC_KEY=pub, HTTP_X_API_SECRET_KEY="nvv_sec_wrong")
        self.assertIn(bad.status_code, (401, 403))

        headers = {"HTTP_X_API_PUBLIC_KEY": pub, "HTTP_X_API_SECRET_KEY": sec}

        # 1. Catálogos
        cat = ext.get("/api/v1/catalogs/", **headers)
        self.assertEqual(cat.status_code, 200)
        self.assertIn("dian_catalogs", cat.json())
        self.assertIn("note_catalogs", cat.json())
        self.assertIn("radian_events", cat.json())

        # 2. Crear cliente
        cust = ext.post(
            "/api/v1/customers/",
            {
                "company_name": "Cliente Externo SAS",
                "dni": "900555444",
                "identity_document_id": "6",
                "type_organization_id": "1",
                "tax_regime_id": "1",
                "tax_level_id": "5",
                "country_id": "45",
                "department_id": "11",
                "city_id": "149",
                "email": "cliente@externo.com",
                "address": "Cra 7 # 10-20",
                "mobile": "3009998877",
            },
            format="json",
            **headers,
        )
        self.assertEqual(cust.status_code, 201)
        customer_id = cust.json()["id"]

        # 3. Crear producto con IVA 19%
        prod = ext.post(
            "/api/v1/products/",
            {
                "name": "Suscripción Software Anual",
                "sku": "SOFT-ANUAL-01",
                "base_price": "100000.00",
                "unit_code": "NIU",
                "tax_behavior": "taxed",
                "taxes": [{"tax_id": "1", "code": "01", "name": "IVA 19%", "rate": "19.00"}],
            },
            format="json",
            **headers,
        )
        self.assertEqual(prod.status_code, 201)
        self.assertEqual(prod.json()["final_price"], "119000.0000")
        variant_id = prod.json()["variant_id"]

        # 4. Crear factura borrador y verificar cálculo Decimal exacto
        inv = ext.post(
            "/api/v1/invoices/",
            {
                "customer_id": customer_id,
                "payment_terms": "cash",
                "lines": [{"variant_id": variant_id, "quantity": "2"}],
            },
            format="json",
            **headers,
        )
        self.assertEqual(inv.status_code, 201)
        self.assertEqual(inv.json()["subtotal_net"], "200000.00")
        self.assertEqual(inv.json()["tax_total"], "38000.00")
        self.assertEqual(inv.json()["total"], "238000.00")

        # 5. Listar notas y documentos RADIAN
        self.assertEqual(ext.get("/api/v1/notes/", **headers).status_code, 200)
        self.assertEqual(ext.get("/api/v1/radian/documents/", **headers).status_code, 200)
