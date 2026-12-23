from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from .models import Lead

User = get_user_model()


class LeadFlowTests(APITestCase):
    def setUp(self):
        self.support = User.objects.create_user(
            email="soporte@nuvvi.local",
            password="Password123*",
            full_name="Soporte Nuvvi",
            admin_role="support",
            is_active=True,
        )
        self.company_user = User.objects.create_user(
            email="cliente@empresa.co",
            password="Password123*",
            full_name="Cliente Demo",
            admin_role="company",
            is_active=True,
        )

    def test_public_capture_creates_and_updates_idempotently_without_leaking_admin_fields(self):
        res1 = self.client.post(
            "/api/public/leads/",
            {
                "source": "comenzar",
                "first_name": "Laura",
                "last_name": "Martínez",
                "phone": "+573001234567",
                "email": "laura@empresa.co",
                "accepted_terms": True,
                "accepted_privacy": True,
                "funnel_stage": "step_1",
            },
            format="json",
        )
        self.assertEqual(res1.status_code, 201)
        token = res1.data["session_token"]
        self.assertNotIn("status", res1.data)
        self.assertNotIn("notes", res1.data)

        # Admin changes manual status to 'following_up'
        self.client.force_authenticate(user=self.support)
        lead = Lead.objects.get(session_token=token)
        patch_res = self.client.patch(
            f"/api/leads/{lead.id}/",
            {"status": "following_up", "assigned_to": self.support.id},
            format="json",
        )
        self.assertEqual(patch_res.status_code, 200)
        self.assertEqual(patch_res.data["status"], "following_up")

        # User advances to step 2 (unauthenticated public endpoint)
        self.client.force_authenticate(user=None)
        res2 = self.client.post(
            "/api/public/leads/",
            {
                "session_token": token,
                "person_type": "juridica",
                "company_name": "Comercializadora Nuvvi S.A.S.",
                "document_type": "NIT",
                "document_number": "800.197.268",
                "verification_digit": "4",
                "modules": ["Facturación electrónica", "Nómina electrónica"],
                "doc_volume": "11_to_50",
                "payroll_size": "3_to_10",
                "funnel_stage": "step_2",
            },
            format="json",
        )
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(Lead.objects.count(), 1)

        lead.refresh_from_db()
        self.assertEqual(lead.funnel_stage, "step_2")
        self.assertEqual(lead.document_number, "800197268")
        # Manual customer service status MUST remain intact
        self.assertEqual(lead.status, "following_up")
        self.assertEqual(lead.assigned_to_id, self.support.id)

        # Going back and re-submitting step 1 must NOT downgrade funnel_stage
        res3 = self.client.post(
            "/api/public/leads/",
            {
                "session_token": token,
                "first_name": "Laura Sofía",
                "funnel_stage": "step_1",
            },
            format="json",
        )
        self.assertEqual(res3.status_code, 200)
        lead.refresh_from_db()
        self.assertEqual(lead.first_name, "Laura Sofía")
        self.assertEqual(lead.funnel_stage, "step_2")

    def test_re_registration_reuses_open_lead_and_auto_converts_on_payment(self):
        from .services import mark_matching_leads_converted

        # First visit creates open lead
        res1 = self.client.post(
            "/api/public/leads/",
            {
                "source": "comenzar",
                "first_name": "ALEJANDRO",
                "last_name": "MARTINEZ",
                "phone": "+573003117559",
                "email": "alejandro@empresa.co",
                "accepted_terms": True,
                "accepted_privacy": True,
                "document_type": "CC",
                "document_number": "1006858288",
                "funnel_stage": "pending_payment",
            },
            format="json",
        )
        self.assertEqual(res1.status_code, 201)
        token1 = res1.data["session_token"]
        lead_id = Lead.objects.get(session_token=token1).id

        # Customer comes back in a NEW browser session (no session_token) -> reuses open lead!
        res2 = self.client.post(
            "/api/public/leads/",
            {
                "source": "comenzar",
                "first_name": "ALEJANDRO",
                "email": "ALEJANDRO@EMPRESA.CO",
                "funnel_stage": "step_1",
            },
            format="json",
        )
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.data["session_token"], token1)
        self.assertEqual(Lead.objects.count(), 1)

        # Payment/subscription activation converts lead automatically (even without session_token)
        converted = mark_matching_leads_converted(
            document_numbers=["1006858288"],
            reason="Pago Wompi aprobado.",
        )
        self.assertEqual(converted, 1)
        lead = Lead.objects.get(pk=lead_id)
        self.assertEqual(lead.status, Lead.Status.CONVERTED)
        self.assertEqual(lead.funnel_stage, Lead.FunnelStage.COMPLETED)
        self.assertTrue(lead.activities.filter(activity_type="status_changed").exists())

    def test_admin_endpoints_reject_anonymous_and_company_users(self):
        self.assertEqual(self.client.get("/api/leads/").status_code, 401)
        self.client.force_authenticate(user=self.company_user)
        self.assertEqual(self.client.get("/api/leads/").status_code, 403)
        self.assertEqual(self.client.get("/api/leads/summary/").status_code, 403)

    def test_support_user_can_list_filter_add_note_and_update_status(self):
        self.client.post(
            "/api/public/leads/",
            {
                "source": "comenzar",
                "first_name": "Carlos",
                "email": "carlos@ejemplo.co",
                "funnel_stage": "step_1",
            },
            format="json",
        )
        lead = Lead.objects.get(email="carlos@ejemplo.co")
        self.client.force_authenticate(user=self.support)

        list_res = self.client.get("/api/leads/?status=to_contact&search=carlos")
        self.assertEqual(list_res.status_code, 200)
        self.assertEqual(list_res.data["count"], 1)

        note_res = self.client.post(
            f"/api/leads/{lead.id}/notes/",
            {
                "activity_type": "contact_attempt",
                "description": "Se llamó dos veces y no respondió.",
                "status": "no_response",
            },
            format="json",
        )
        self.assertEqual(note_res.status_code, 201)
        self.assertEqual(note_res.data["status"], "no_response")
        self.assertGreaterEqual(len(note_res.data["activities"]), 3)

        summary_res = self.client.get("/api/leads/summary/")
        self.assertEqual(summary_res.status_code, 200)
        self.assertEqual(summary_res.data["by_status"]["no_response"], 1)

    def test_delete_lead_cascades_activities_preserves_orders_and_blocks_unauthorized(self):
        from apps.audit.models import AuditLog
        from apps.billing.models import CheckoutOrder
        from .models import LeadActivity

        self.client.post(
            "/api/public/leads/",
            {
                "source": "comenzar",
                "first_name": "Eliminar",
                "last_name": "Prueba",
                "email": "eliminar@ejemplo.co",
                "funnel_stage": "step_2",
            },
            format="json",
        )
        lead = Lead.objects.get(email="eliminar@ejemplo.co")
        order = CheckoutOrder.objects.create(
            reference="NVV-LEAD-DEL-1",
            lead=lead,
            environment="sandbox",
            offer_kind="plan",
            offer_id=1,
            offer_name="NUVVI Inicio",
            billing_cycle="monthly",
            currency="COP",
            amount_in_cents=27900000,
        )

        # Anonymous blocked
        self.assertEqual(self.client.delete(f"/api/leads/{lead.id}/").status_code, 401)
        # Company user blocked
        self.client.force_authenticate(user=self.company_user)
        self.assertEqual(self.client.delete(f"/api/leads/{lead.id}/").status_code, 403)
        self.assertTrue(Lead.objects.filter(pk=lead.id).exists())

        # Internal manager deletes cleanly
        self.client.force_authenticate(user=self.support)
        res = self.client.delete(f"/api/leads/{lead.id}/")
        self.assertEqual(res.status_code, 204)
        self.assertFalse(Lead.objects.filter(pk=lead.id).exists())
        self.assertFalse(LeadActivity.objects.filter(lead_id=lead.id).exists())

        # Checkout order stays intact (lead set to NULL)
        order.refresh_from_db()
        self.assertIsNone(order.lead_id)

        # Audit log recorded
        self.assertTrue(AuditLog.objects.filter(action="prospecto_eliminado").exists())
