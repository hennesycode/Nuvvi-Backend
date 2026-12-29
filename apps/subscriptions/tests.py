from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.plans.models import Plan
from apps.tenants.models import Tenant
from .models import Subscription, SubscriptionHistory, SubscriptionPayment
from .services import (add_billing_period, expire_due_subscriptions,
                       record_external_payment_confirmation)


class SubscriptionApiTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("commercial@example.com", "pw", full_name="Commercial Admin")
        self.finance = User.objects.create_user("finance@example.com", "pw", full_name="Finance", admin_role=User.ROLE_FINANCE)
        self.support = User.objects.create_user("support@example.com", "pw", full_name="Support", admin_role=User.ROLE_SUPPORT)
        self.customer = User.objects.create_user("customer@example.com", "pw", full_name="Customer")
        self.tenant = Tenant.objects.create(name="Account One")
        self.other_tenant = Tenant.objects.create(name="Account Two")
        self.plan = Plan.objects.create(code="basic", name="Basic", monthly_price=Decimal("100.00"),
                                        yearly_price=Decimal("1000.00"), is_active=True)
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def make_subscription(self, tenant=None, **overrides):
        start = timezone.now() - timedelta(days=1)
        values = {"tenant": tenant or self.tenant, "plan": self.plan, "status": Subscription.Status.PENDING,
                  "billing_cycle": Subscription.BillingCycle.MONTHLY,
                  "current_period_start": start, "current_period_end": start + timedelta(days=30)}
        values.update(overrides)
        sub = Subscription(**values)
        sub.snapshot_current_plan()
        sub.limits_snapshot = {"invoicing": {"max_users": 1}}
        sub.save()
        return sub

    def new_payment(self, subscription, amount, **payload):
        response = self.client.post("/api/subscription-payments/", {
            "subscription": subscription.pk, "amount": str(amount), **payload,
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return SubscriptionPayment.objects.get(pk=response.data["id"])

    def verify(self, payment, decision="confirm", paid_at=None, **extra):
        return self.client.post(f"/api/subscription-payments/{payment.pk}/verify/", {
            "decision": decision, "paid_at": paid_at or timezone.now().isoformat(),
            "evidence_reference": f"receipt-{payment.pk}", "notes": "Conciliado contra extracto", **extra,
        }, format="json")

    def test_trial_or_manual_active_status_never_grants_paid_entitlement(self):
        subscription = self.make_subscription(status=Subscription.Status.TRIALING)
        self.assertFalse(subscription.has_paid_access_at(module="invoicing"))
        response = self.client.post(f"/api/subscriptions/{subscription.pk}/transition/",
                                    {"status": "active"}, format="json")
        self.assertEqual(response.status_code, 400)
        subscription.status = Subscription.Status.ACTIVE
        subscription.save(update_fields=["status"])
        self.assertFalse(subscription.has_paid_access_at(module="invoicing"))

    def test_finance_can_review_payment_but_support_and_customer_cannot(self):
        payment = self.new_payment(self.make_subscription(), "100")
        for user in (self.support, self.customer):
            self.client.force_authenticate(user)
            response = self.verify(payment)
            self.assertEqual(response.status_code, 403)
        self.client.force_authenticate(self.finance)
        self.assertEqual(self.verify(payment).status_code, 200)
        payment.refresh_from_db()
        payment.subscription.refresh_from_db()
        self.assertEqual(payment.subscription.status, Subscription.Status.ACTIVE)
        self.client.force_authenticate(self.finance)
        list_response = self.client.get("/api/subscriptions/")
        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(self.client.get(f"/api/subscriptions/{payment.subscription_id}/").status_code, 200)
        self.assertEqual(self.client.patch(f"/api/subscriptions/{payment.subscription_id}/",
                                           {"status": "inactive"}, format="json").status_code, 403)

    def test_generic_post_cannot_confirm_and_manual_verification_is_audited_idempotently(self):
        sub = self.make_subscription()
        payment = self.new_payment(sub, "100", status="confirmed", external_evidence={"paid": True},
                                   externally_verified_at=timezone.now().isoformat())
        self.assertEqual(payment.status, SubscriptionPayment.Status.PENDING)
        response = self.verify(payment)
        self.assertEqual(response.status_code, 200, response.data)
        payment.refresh_from_db()
        self.assertEqual(payment.status, SubscriptionPayment.Status.CONFIRMED)
        self.assertEqual(payment.verified_by, self.admin)
        self.assertTrue(payment.externally_verified_at)
        self.assertEqual(payment.external_evidence["manual_decision"], "confirm")
        self.assertTrue(SubscriptionHistory.objects.filter(subscription=sub, actor=self.admin,
            action="payment_manually_confirm").exists())
        paid_at = payment.external_evidence["manual_request"]["paid_at"]
        self.assertEqual(self.verify(payment, paid_at=paid_at).status_code, 200)
        self.assertEqual(SubscriptionHistory.objects.filter(subscription=sub, action="payment_manually_confirm").count(), 1)
        self.assertEqual(self.verify(payment, paid_at=paid_at, notes="again").status_code, 400)

    def test_manual_payment_cannot_be_confirmed_with_future_paid_at(self):
        payment = self.new_payment(self.make_subscription(), "100")
        future_paid_at = (timezone.now() + timedelta(days=1)).isoformat()
        response = self.verify(payment, paid_at=future_paid_at)
        self.assertEqual(response.status_code, 400)
        payment.refresh_from_db()
        self.assertEqual(payment.status, SubscriptionPayment.Status.PENDING)

    def test_active_subscription_can_be_archived_with_audited_transition(self):
        subscription = self.make_subscription()
        payment = self.new_payment(subscription, "100")
        self.assertEqual(self.verify(payment).status_code, 200)
        subscription.refresh_from_db()

        response = self.client.post(f"/api/subscriptions/{subscription.pk}/transition/",
                                    {"status": "archived", "reason": "Fin de relación comercial"},
                                    format="json")
        self.assertEqual(response.status_code, 200, response.data)
        subscription.refresh_from_db()
        self.assertEqual(subscription.status, Subscription.Status.ARCHIVED)
        self.assertTrue(SubscriptionHistory.objects.filter(
            subscription=subscription, action="transition", to_status=Subscription.Status.ARCHIVED,
        ).exists())

    def test_create_api_builds_calendar_period_and_pending_pricing_snapshot(self):
        planned_start = datetime(2028, 1, 31, 10, tzinfo=dt_timezone.utc)
        response = self.client.post("/api/subscriptions/", {
            "tenant": self.tenant.pk, "plan": self.plan.pk, "billing_cycle": "monthly",
            "planned_start": planned_start.isoformat(), "agreed_price": "87.50",
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["status"], Subscription.Status.PENDING)
        self.assertEqual(parse_datetime(response.data["current_period_start"]), planned_start)
        self.assertEqual(parse_datetime(response.data["current_period_end"]),
                         datetime(2028, 2, 29, 10, tzinfo=dt_timezone.utc))
        self.assertEqual(response.data["planned_period_start"], response.data["current_period_start"])
        self.assertEqual(response.data["planned_period_end"], response.data["current_period_end"])
        self.assertEqual(response.data["billing_anchor_day"], 31)
        self.assertEqual(response.data["pricing_breakdown"]["base_price"], "87.50")
        self.assertEqual(response.data["plan_snapshot"]["price_source"], "agreed_price")

    def test_create_api_accepts_bundle_and_quote_only_requires_agreed_price(self):
        from apps.plans.models import PlanBundle

        payroll = Plan.objects.create(code="payroll", name="Payroll", plan_type=Plan.PlanType.PAYROLL_ADDON,
                                      monthly_price=Decimal("50.00"), yearly_price=Decimal("500.00"))
        bundle = PlanBundle.objects.create(slug="combo", name="Combo", billing_plan=self.plan,
                                           payroll_plan=payroll, is_active=True)
        response = self.client.post("/api/subscriptions/", {
            "tenant": self.tenant.pk, "bundle": bundle.pk, "billing_cycle": "quarterly",
            "planned_start": timezone.now().isoformat(),
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["plan_snapshot"]["price_source"], "catalog_monthly_price")
        self.assertEqual(response.data["pricing_breakdown"]["catalog_discount_percent"], 5)

    def test_paid_access_starts_at_planned_start_or_later_verification_without_backdating(self):
        future_start = timezone.now() + timedelta(days=3)
        before_start = self.client.post("/api/subscriptions/", {
            "tenant": self.tenant.pk, "plan": self.plan.pk, "billing_cycle": "monthly",
            "planned_start": future_start.isoformat(),
        }, format="json")
        self.assertEqual(before_start.status_code, 201, before_start.data)
        future_sub = Subscription.objects.get(pk=before_start.data["id"])
        early_payment = self.new_payment(future_sub, "100")
        self.assertEqual(self.verify(early_payment).status_code, 200)
        future_sub.refresh_from_db()
        self.assertFalse(future_sub.has_paid_access_at(at=future_start - timedelta(seconds=1), module="invoicing"))
        self.assertTrue(future_sub.has_paid_access_at(at=future_start, module="invoicing"))

        already_started = timezone.now() - timedelta(days=2)
        late = self.client.post("/api/subscriptions/", {
            "tenant": self.other_tenant.pk, "plan": self.plan.pk, "billing_cycle": "monthly",
            "planned_start": already_started.isoformat(),
        }, format="json")
        self.assertEqual(late.status_code, 201, late.data)
        late_sub = Subscription.objects.get(pk=late.data["id"])
        late_payment = self.new_payment(late_sub, "100")
        before_verification = timezone.now()
        response = self.verify(late_payment)
        self.assertEqual(response.status_code, 200, response.data)
        late_payment.refresh_from_db()
        late_sub.refresh_from_db()
        self.assertFalse(late_sub.has_paid_access_at(at=before_verification, module="invoicing"))
        self.assertTrue(late_sub.has_paid_access_at(at=late_payment.externally_verified_at, module="invoicing"))

    def test_manual_reject_fail_and_refund_actions_are_explicit_and_audited(self):
        sub = self.make_subscription()
        rejected = self.new_payment(sub, "20", payment_kind="partial")
        self.assertEqual(self.verify(rejected, decision="reject").status_code, 200)
        rejected.refresh_from_db()
        self.assertEqual(rejected.status, SubscriptionPayment.Status.FAILED)
        confirmed = self.new_payment(sub, "100")
        self.assertEqual(self.verify(confirmed).status_code, 200)
        response = self.client.post(f"/api/subscription-payments/{confirmed.pk}/refund/",
                                    {"reason": "Reversado en banco"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        confirmed.refresh_from_db()
        self.assertEqual(confirmed.status, SubscriptionPayment.Status.REFUNDED)
        self.assertTrue(SubscriptionHistory.objects.filter(subscription=sub, action="payment_refunded").exists())

    def test_partial_payments_need_exact_total_and_are_allocated_to_period(self):
        sub = self.make_subscription()
        first = self.new_payment(sub, "40", payment_kind="partial")
        second = self.new_payment(sub, "60", payment_kind="partial")
        self.assertEqual(self.verify(first).status_code, 200)
        sub.refresh_from_db()
        self.assertEqual(sub.status, Subscription.Status.PENDING)
        self.assertEqual(self.verify(second).status_code, 200)
        sub.refresh_from_db()
        self.assertEqual(sub.status, Subscription.Status.ACTIVE)
        self.assertTrue(sub.has_paid_access_at(company=None, module="invoicing"))
        self.assertEqual(first.period_start, sub.current_period_start)

    def test_overpayment_does_not_count_as_exact_coverage(self):
        sub = self.make_subscription()
        payment = self.new_payment(sub, "100.01", payment_kind="partial")
        self.assertEqual(self.verify(payment).status_code, 400)
        sub.refresh_from_db()
        self.assertEqual(sub.status, Subscription.Status.PENDING)
        self.assertFalse(sub.has_paid_access_at(module="invoicing"))

    def test_catalog_price_formulas_and_agreed_price_snapshot(self):
        cases = (("monthly", "100.00"), ("quarterly", "300.00"),
                 ("semiannual", "600.00"), ("yearly", "1000.00"))
        for cycle, price in cases:
            sub = self.make_subscription(billing_cycle=cycle)
            self.assertEqual(sub.price_snapshot, Decimal(price))
            self.assertEqual(sub.plan_snapshot["frequency"], cycle)
            self.assertIn("price_source", sub.plan_snapshot)
        self.plan.yearly_price = None
        self.plan.save()
        annual = self.make_subscription(billing_cycle="yearly")
        self.assertEqual(annual.price_snapshot, Decimal("1200.00"))
        missing = Plan.objects.create(code="quote", name="Quote only", monthly_price=None, yearly_price=None)
        sub = Subscription(tenant=self.tenant, plan=missing, current_period_start=timezone.now(),
                           current_period_end=timezone.now() + timedelta(days=30))
        with self.assertRaises(ValidationError):
            sub.snapshot_current_plan()
        sub.snapshot_current_plan(agreed_price=Decimal("42.00"))
        self.assertEqual(sub.plan_snapshot["price_source"], "agreed_price")
        self.assertIsNone(sub.plan_snapshot["catalog_discount_percent"])

    def test_planned_renewal_uses_calendar_anchor_and_activates_only_when_paid(self):
        sub = self.make_subscription()
        sub.current_period_start = datetime(2027, 1, 31, tzinfo=dt_timezone.utc)
        sub.current_period_end = datetime(2027, 2, 28, tzinfo=dt_timezone.utc)
        sub.billing_anchor_day = 31
        sub.status = Subscription.Status.ACTIVE
        sub.save()
        response = self.client.post(f"/api/subscriptions/{sub.pk}/renew/", {}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        sub.refresh_from_db()
        self.assertEqual(sub.planned_period_start, sub.current_period_end)
        self.assertEqual(sub.planned_period_end.date(), datetime(2027, 3, 31).date())
        payment = self.new_payment(sub, "100", payment_kind="renewal")
        self.assertEqual(self.verify(payment).status_code, 200)
        sub.refresh_from_db()
        self.assertNotEqual(sub.current_period_start, payment.period_start)
        self.assertEqual(sub.planned_period_start, payment.period_start)
        self.assertTrue(sub.has_paid_access_at(at=payment.period_start, module="invoicing"))
        expire_due_subscriptions(now=payment.period_start)
        sub.refresh_from_db()
        self.assertEqual(sub.current_period_start, payment.period_start)
        self.assertIsNone(sub.planned_period_start)

    def test_calendar_period_clamps_leap_year_and_preserves_anchor(self):
        anchor = 31
        jan = datetime(2024, 1, 31, 9, tzinfo=dt_timezone.utc)
        feb = add_billing_period(jan, "monthly", anchor)
        self.assertEqual(feb, datetime(2024, 2, 29, 9, tzinfo=dt_timezone.utc))
        self.assertEqual(add_billing_period(feb, "monthly", anchor), datetime(2024, 3, 31, 9, tzinfo=dt_timezone.utc))
        self.assertEqual(add_billing_period(jan, "quarterly", anchor).date(), datetime(2024, 4, 30).date())
        self.assertEqual(add_billing_period(jan, "semiannual", anchor).date(), datetime(2024, 7, 31).date())
        self.assertEqual(add_billing_period(jan, "yearly", anchor).date(), datetime(2025, 1, 31).date())

    def test_access_grace_and_idempotent_expiration_boundary(self):
        now = timezone.now()
        sub = self.make_subscription(status=Subscription.Status.PAST_DUE,
            current_period_start=now - timedelta(days=35), current_period_end=now - timedelta(days=5))
        # No confirmed coverage: status alone never grants paid access.
        self.assertFalse(sub.has_paid_access_at(at=sub.current_period_end + timedelta(days=4), module="invoicing"))
        self.assertEqual(expire_due_subscriptions(now=sub.current_period_end + timedelta(days=5)), [sub.pk])
        sub.refresh_from_db()
        self.assertEqual(sub.status, Subscription.Status.INACTIVE)
        self.assertEqual(expire_due_subscriptions(now=sub.current_period_end + timedelta(days=6)), [])

    def test_paid_past_due_grace_has_access_until_five_day_boundary(self):
        sub = self.make_subscription()
        payment = self.new_payment(sub, "100")
        self.assertEqual(self.verify(payment).status_code, 200)
        sub.refresh_from_db()
        sub.status = Subscription.Status.PAST_DUE
        sub.save(update_fields=["status"])
        self.assertTrue(sub.has_paid_access_at(at=sub.current_period_end + timedelta(days=4), module="invoicing"))
        self.assertFalse(sub.has_paid_access_at(at=sub.current_period_end + timedelta(days=5), module="invoicing"))

    def test_company_tenant_and_module_entitlement_are_required(self):
        sub = self.make_subscription()
        payment = self.new_payment(sub, "100")
        self.verify(payment)
        sub.refresh_from_db()
        self.assertTrue(sub.has_paid_access_at(module="invoicing"))
        self.assertFalse(sub.has_paid_access_at(module="payroll"))
        self.assertFalse(sub.has_paid_access_at(company=type("Company", (), {"tenant_id": self.other_tenant.pk})(), module="invoicing"))

    def test_plan_change_preserves_history_and_refreshes_price_snapshot(self):
        sub = self.make_subscription()
        previous_snapshot = sub.plan_snapshot
        replacement = Plan.objects.create(code="pro", name="Pro", monthly_price=Decimal("250.00"),
                                          yearly_price=Decimal("2500.00"), is_active=True)
        response = self.client.post(f"/api/subscriptions/{sub.pk}/change-plan/", {"plan": replacement.pk}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        history = SubscriptionHistory.objects.get(subscription=sub, action="plan_changed")
        self.assertEqual(history.details["from"], previous_snapshot)
        self.assertEqual(response.data["plan_snapshot"]["name"], "Pro")

    def test_external_service_confirmation_keeps_verified_actor(self):
        sub = self.make_subscription()
        payment = self.new_payment(sub, "100")
        with self.assertRaises(ValidationError):
            record_external_payment_confirmation(payment_id=payment.pk, provider="", provider_reference="", evidence={})
        confirmed = record_external_payment_confirmation(payment_id=payment.pk, provider="gateway",
            provider_reference="receipt-external", evidence={"signature_valid": True}, actor=self.admin)
        self.assertEqual(confirmed.status, SubscriptionPayment.Status.CONFIRMED)
        self.assertEqual(confirmed.verified_by, self.admin)

    def test_reconcile_tenant_module_balances_and_breakdown(self):
        from apps.billing.models import SubscriptionModuleBalance
        from apps.companies.models import Company
        from apps.subscriptions.matias_quota_service import (
            get_subscription_consumption_breakdown,
            reconcile_tenant_module_balances,
        )

        sub = self.make_subscription(
            status=Subscription.Status.ACTIVE,
            matias_assigned_documents=13,
            matias_consumed_documents=12,
        )
        company = Company.objects.create(
            tenant=self.tenant,
            nit="900111222",
            legal_name="Empresa Cuota SAS",
        )
        balance = SubscriptionModuleBalance.objects.create(
            tenant=self.tenant,
            subscription=sub,
            company=company,
            module="invoicing",
            quota=13,
            consumed_documents=7,
            committed_documents=6,
            period_starts_at=sub.current_period_start,
            period_ends_at=sub.current_period_end,
        )

        reconcile_tenant_module_balances(sub, matias_assigned=13, matias_consumed=12)
        balance.refresh_from_db()
        self.assertEqual(balance.quota, 13)
        self.assertEqual(balance.consumed_documents, 12)
        self.assertEqual(balance.committed_documents, 0)

        breakdown = get_subscription_consumption_breakdown(sub)
        self.assertEqual(breakdown["nuvvi_validated_total"], 0)
        self.assertEqual(breakdown["in_flight_committed"], 0)
        self.assertEqual(breakdown["external_or_unlinked"], 12)


class SubscriptionCommercialControlsTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            email="sub-admin@example.com",
            password="test-password",
            full_name="Super Admin",
            admin_role="superadmin",
        )
        self.tenant = Tenant.objects.create(name="EMPRESA DEMO SAS", nit="900777888")
        self.plan_basic = Plan.objects.create(
            code="nuvvi-inicio-test",
            name="NUVVI Inicio",
            monthly_price=Decimal("24900.00"),
            yearly_price=Decimal("249000.00"),
            annual_document_quota=10,
            is_active=True,
        )
        self.plan_growth = Plan.objects.create(
            code="nuvvi-crecimiento-test",
            name="NUVVI Crecimiento",
            monthly_price=Decimal("59900.00"),
            yearly_price=Decimal("599000.00"),
            annual_document_quota=50,
            is_active=True,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)

    def test_duplicate_subscription_blocked_immediate_upgrade_accumulates_and_grant_documents(self):
        now = timezone.now()
        # 1. Crear primera suscripción
        create_res = self.client.post(
            "/api/subscriptions/",
            {
                "tenant": self.tenant.pk,
                "plan": self.plan_basic.pk,
                "billing_cycle": "monthly",
                "planned_start": now.isoformat(),
            },
            format="json",
        )
        self.assertEqual(create_res.status_code, 201, create_res.data)
        sub_id = create_res.json()["id"]

        # 2. No permite crear otra suscripción para la misma empresa
        dup_res = self.client.post(
            "/api/subscriptions/",
            {
                "tenant": self.tenant.pk,
                "plan": self.plan_growth.pk,
                "billing_cycle": "monthly",
                "planned_start": now.isoformat(),
            },
            format="json",
        )
        self.assertEqual(dup_res.status_code, 400)

        # 3. Pago con monto distinto al valor de la suscripción es rechazado
        bad_pay = self.client.post(
            "/api/subscription-payments/",
            {"subscription": sub_id, "amount": "10000.00", "payment_kind": "initial", "payment_method": "manual"},
            format="json",
        )
        self.assertEqual(bad_pay.status_code, 400)

        good_pay = self.client.post(
            "/api/subscription-payments/",
            {"subscription": sub_id, "amount": "24900.00", "payment_kind": "initial", "payment_method": "manual"},
            format="json",
        )
        self.assertEqual(good_pay.status_code, 201)

        # 4. Cambio de plan inmediato acumula los 10 documentos pendientes al nuevo plan (50 + 10 = 60)
        #    y genera automáticamente el pago pendiente por el nuevo plan ($59.900)
        sub = Subscription.objects.get(pk=sub_id)
        sub.matias_assigned_documents = 10
        sub.matias_consumed_documents = 0
        sub.save(update_fields=["matias_assigned_documents", "matias_consumed_documents"])

        chg = self.client.post(
            f"/api/subscriptions/{sub_id}/change-plan/",
            {"plan": self.plan_growth.pk, "billing_cycle": "monthly", "effective_mode": "immediate"},
            format="json",
        )
        self.assertEqual(chg.status_code, 200)
        sub.refresh_from_db()
        self.assertEqual(sub.plan_id, self.plan_growth.pk)
        self.assertEqual(sub.rollover_documents, 10)
        self.assertEqual(sub.matias_assigned_documents, 60)
        self.assertEqual(sub.status, Subscription.Status.PENDING)
        self.assertTrue(
            SubscriptionPayment.objects.filter(
                subscription=sub, amount=Decimal("59900.00"), status=SubscriptionPayment.Status.PENDING
            ).exists()
        )

        # 4b. Si todos los documentos estaban consumidos (0 disponibles), rollover_documents queda en 0
        sub.matias_assigned_documents = 13
        sub.matias_consumed_documents = 13
        sub.rollover_documents = 3
        sub.save(update_fields=["matias_assigned_documents", "matias_consumed_documents", "rollover_documents"])
        chg2 = self.client.post(
            f"/api/subscriptions/{sub_id}/change-plan/",
            {"plan": self.plan_growth.pk, "billing_cycle": "monthly", "effective_mode": "immediate"},
            format="json",
        )
        self.assertEqual(chg2.status_code, 200)
        sub.refresh_from_db()
        self.assertEqual(sub.rollover_documents, 0)
        self.assertEqual(sub.matias_assigned_documents, 50)

        # 5. Agregar 5 documentos adicionales con motivo, vigencia 3 meses y pago
        grant = self.client.post(
            f"/api/subscriptions/{sub_id}/grant-documents/",
            {
                "documents_count": 5,
                "reason": "Recarga comercial acordada",
                "validity_preset": "3_months",
                "paid": True,
                "amount": "15000.00",
                "payment_method": "transfer",
                "provider_reference": "TRF-9988",
            },
            format="json",
        )
        self.assertEqual(grant.status_code, 200)
        sub.refresh_from_db()
        self.assertEqual(sub.matias_assigned_documents, 55)
        self.assertEqual(sub.rollover_documents, 5)
        self.assertTrue(SubscriptionHistory.objects.filter(subscription=sub, action="documents_granted").exists())
        topup_pay = SubscriptionPayment.objects.get(subscription=sub, provider_reference="TRF-9988", status="confirmed")
        del_topup = self.client.delete(f"/api/subscription-payments/{topup_pay.pk}/")
        self.assertEqual(del_topup.status_code, 204)
        sub.refresh_from_db()
        self.assertEqual(sub.matias_assigned_documents, 50)
        self.assertEqual(sub.rollover_documents, 0)

    def test_verify_renewal_payment_uses_pending_plan_price(self):
        now = timezone.now()
        sub = Subscription.objects.create(
            tenant=self.tenant,
            plan=self.plan_basic,
            status=Subscription.Status.ACTIVE,
            billing_cycle=Subscription.BillingCycle.MONTHLY,
            current_period_start=now - timedelta(days=5),
            current_period_end=now + timedelta(days=25),
            planned_period_start=now + timedelta(days=25),
            planned_period_end=now + timedelta(days=55),
        )
        sub.snapshot_current_plan()
        sub.save()

        # Programar cambio de plan para próximo período (59.900 > 24.900)
        chg = self.client.post(
            f"/api/subscriptions/{sub.pk}/change-plan/",
            {"plan": self.plan_growth.pk, "billing_cycle": "monthly", "effective_mode": "next_period"},
            format="json",
        )
        self.assertEqual(chg.status_code, 200)

        # Registrar pago de renovación por $59.900 y confirmarlo
        pay = self.client.post(
            "/api/subscription-payments/",
            {"subscription": sub.pk, "amount": "59900.00", "payment_kind": "renewal", "payment_method": "manual"},
            format="json",
        )
        self.assertEqual(pay.status_code, 201, pay.data)
        pay_id = pay.json()["id"]

        ver = self.client.post(
            f"/api/subscription-payments/{pay_id}/verify/",
            {
                "decision": "confirm",
                "paid_at": now.isoformat(),
                "evidence_reference": "REF-59900",
                "notes": "Pago renovación plan crecimiento",
            },
            format="json",
        )
        self.assertEqual(ver.status_code, 200, ver.data)
        self.assertEqual(ver.json()["status"], "confirmed")

        # Eliminar pago confirmado queda permitido, auditable y en historial
        del_pay = self.client.delete(f"/api/subscription-payments/{pay_id}/")
        self.assertEqual(del_pay.status_code, 204)
        self.assertFalse(SubscriptionPayment.objects.filter(pk=pay_id).exists())
        self.assertTrue(SubscriptionHistory.objects.filter(subscription=sub, action="payment_deleted").exists())

    def test_plan_price_update_preserves_paid_period_and_applies_to_next_renewal(self):
        from .services import schedule_auto_renewal, subscription_period_amount, expire_due_subscriptions

        now = timezone.now()
        sub = Subscription.objects.create(
            tenant=self.tenant,
            plan=self.plan_basic,  # 24900.00
            status=Subscription.Status.ACTIVE,
            billing_cycle=Subscription.BillingCycle.MONTHLY,
            current_period_start=now - timedelta(days=5),
            current_period_end=now + timedelta(days=25),
            auto_renew=True,
        )
        sub.snapshot_current_plan()
        sub.save()

        # Pago confirmado del mes actual por $24.900
        month1_payment = SubscriptionPayment.objects.create(
            subscription=sub,
            period_start=sub.current_period_start,
            period_end=sub.current_period_end,
            payment_kind="initial",
            plan_name_snapshot=self.plan_basic.name,
            amount=Decimal("24900.00"),
            currency="COP",
            payment_method="wompi",
            status=SubscriptionPayment.Status.CONFIRMED,
            provider="wompi",
            provider_reference="REF-M1",
            externally_verified_at=now - timedelta(days=5),
            external_evidence={"source": "wompi"},
            paid_at=now - timedelta(days=5),
        )

        # Actualizar tarifa del plan en catálogo: $24.900 -> $34.900
        self.plan_basic.monthly_price = Decimal("34900.00")
        self.plan_basic.save(update_fields=["monthly_price"])

        sub.refresh_from_db()
        month1_payment.refresh_from_db()
        # 1) El pago ya realizado y el mes actual NO se modifican
        self.assertEqual(month1_payment.amount, Decimal("24900.00"))
        self.assertEqual(sub.price_snapshot, Decimal("24900.00"))
        self.assertEqual(subscription_period_amount(sub), Decimal("24900.00"))

        # 2) El siguiente mes (renovación) sí cobra la nueva tarifa ($34.900)
        renewal_payment = schedule_auto_renewal(sub)
        self.assertIsNotNone(renewal_payment)
        self.assertEqual(renewal_payment.amount, Decimal("34900.00"))

        # Rechaza registrar pago manual con tarifa vieja ($24.900)
        old_pay = self.client.post(
            "/api/subscription-payments/",
            {"subscription": sub.pk, "amount": "24900.00", "payment_kind": "renewal", "payment_method": "manual"},
            format="json",
        )
        self.assertEqual(old_pay.status_code, 400)

        # Acepta verificar la renovación por la nueva tarifa ($34.900)
        ver = self.client.post(
            f"/api/subscription-payments/{renewal_payment.pk}/verify/",
            {
                "decision": "confirm",
                "paid_at": now.isoformat(),
                "evidence_reference": "REF-M2-34900",
                "notes": "Pago renovación con nueva tarifa",
            },
            format="json",
        )
        self.assertEqual(ver.status_code, 200, ver.data)

        # Al iniciar el nuevo periodo, la suscripción toma el snapshot actualizado ($34.900)
        expire_due_subscriptions(now=sub.planned_period_start + timedelta(minutes=1))
        sub.refresh_from_db()
        month1_payment.refresh_from_db()
        renewal_payment.refresh_from_db()
        self.assertEqual(sub.price_snapshot, Decimal("34900.00"))
        self.assertEqual(renewal_payment.amount, Decimal("34900.00"))
        # Histórico intacto
        self.assertEqual(month1_payment.amount, Decimal("24900.00"))


class SubscriptionElectronicInvoicingTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("einvoice-admin@example.com", "pw", full_name="Admin FE")
        self.finance = User.objects.create_user(
            "einvoice-fin@example.com", "pw", full_name="Finance FE", admin_role=User.ROLE_FINANCE
        )
        self.tenant_fe = Tenant.objects.create(name="Cliente Con FE", nit="900111222", email="fe@cliente.co")
        self.tenant_no_fe = Tenant.objects.create(name="Cliente Sin FE", nit="900333444", email="nofe@cliente.co")
        self.plan = Plan.objects.create(
            code="fe-plan", name="Plan FE Test", monthly_price=Decimal("50000.00"), is_active=True
        )
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def _create_sub(self, tenant, requires_fe=None):
        payload = {
            "tenant": tenant.pk,
            "plan": self.plan.pk,
            "billing_cycle": "monthly",
            "planned_start": timezone.now().isoformat(),
        }
        if requires_fe is not None:
            payload["requires_electronic_invoice"] = requires_fe
        res = self.client.post("/api/subscriptions/", payload, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        return Subscription.objects.get(pk=res.data["id"])

    def test_flag_defaults_true_persists_false_filters_and_updates_finance_summary(self):
        from django.test import override_settings
        from apps.invoicing.models import SalesInvoice

        sub_fe = self._create_sub(self.tenant_fe)  # default True
        sub_no_fe = self._create_sub(self.tenant_no_fe, requires_fe=False)
        self.assertTrue(sub_fe.requires_electronic_invoice)
        self.assertFalse(sub_no_fe.requires_electronic_invoice)

        # Filtro por API
        only_no_fe = self.client.get("/api/subscriptions/?requires_electronic_invoice=false")
        self.assertEqual(only_no_fe.status_code, 200)
        self.assertEqual([row["id"] for row in only_no_fe.data["results"]], [sub_no_fe.pk])

        # Crear y confirmar pago para ambos (ejecutando on_commit)
        pay_fe_res = self.client.post(
            "/api/subscription-payments/",
            {"subscription": sub_fe.pk, "amount": "50000.00", "payment_kind": "initial", "payment_method": "manual"},
            format="json",
        )
        pay_no_fe_res = self.client.post(
            "/api/subscription-payments/",
            {"subscription": sub_no_fe.pk, "amount": "50000.00", "payment_kind": "initial", "payment_method": "manual"},
            format="json",
        )
        self.assertEqual(pay_fe_res.status_code, 201)
        self.assertEqual(pay_no_fe_res.status_code, 201)
        self.assertTrue(pay_fe_res.data["subscription_detail"]["requires_electronic_invoice"])
        self.assertFalse(pay_no_fe_res.data["subscription_detail"]["requires_electronic_invoice"])

        with override_settings(MATIAS_INVOICE_EMISSION_ENABLED=False, MATIAS_SANDBOX_EMISSION_ENABLED=False):
            with self.captureOnCommitCallbacks(execute=True):
                res_fe = self.client.post(
                    f"/api/subscription-payments/{pay_fe_res.data['id']}/verify/",
                    {
                        "decision": "confirm",
                        "paid_at": timezone.now().isoformat(),
                        "evidence_reference": "REF-FE-1",
                        "notes": "Confirmado FE",
                    },
                    format="json",
                )
                res_no_fe = self.client.post(
                    f"/api/subscription-payments/{pay_no_fe_res.data['id']}/verify/",
                    {
                        "decision": "confirm",
                        "paid_at": timezone.now().isoformat(),
                        "evidence_reference": "REF-NOFE-1",
                        "notes": "Confirmado sin FE",
                    },
                    format="json",
                )
        self.assertEqual(res_fe.status_code, 200, res_fe.data)
        self.assertEqual(res_no_fe.status_code, 200, res_no_fe.data)

        # Solo la suscripción con FE creó borrador en SalesInvoice
        self.assertEqual(
            SalesInvoice.objects.filter(customer_snapshot__subscription_id=sub_fe.pk).count(), 1
        )
        self.assertEqual(
            SalesInvoice.objects.filter(customer_snapshot__subscription_id=sub_no_fe.pk).count(), 0
        )
        self.assertTrue(
            SubscriptionHistory.objects.filter(subscription=sub_fe, action="electronic_invoice_created").exists()
        )
        self.assertTrue(
            SubscriptionHistory.objects.filter(subscription=sub_no_fe, action="electronic_invoice_skipped").exists()
        )

        # Finanzas incluye AMBAS suscripciones y pagos, y desglosa FE vs Sin FE
        summary = self.client.get("/api/subscriptions/billing-summary/")
        self.assertEqual(summary.status_code, 200)
        self.assertEqual(summary.data["total_subscriptions"], 2)
        self.assertEqual(Decimal(summary.data["mrr_estimate"]), Decimal("100000.00"))
        self.assertEqual(Decimal(summary.data["confirmed_payments_amount"]), Decimal("100000.00"))
        self.assertEqual(summary.data["electronic_invoice_subscriptions_count"], 1)
        self.assertEqual(summary.data["non_electronic_invoice_subscriptions_count"], 1)
        self.assertEqual(Decimal(summary.data["electronic_invoice_confirmed_amount"]), Decimal("50000.00"))
        self.assertEqual(Decimal(summary.data["non_electronic_invoice_confirmed_amount"]), Decimal("50000.00"))

        # Renovación conserva requires_electronic_invoice=False y tampoco genera factura
        sub_no_fe.refresh_from_db()
        renew_res = self.client.post(f"/api/subscriptions/{sub_no_fe.pk}/renew/")
        self.assertEqual(renew_res.status_code, 200, renew_res.data)
        self.assertFalse(renew_res.data["requires_electronic_invoice"])
        renew_pay = self.client.post(
            "/api/subscription-payments/",
            {"subscription": sub_no_fe.pk, "amount": "50000.00", "payment_kind": "renewal", "payment_method": "manual"},
            format="json",
        )
        self.assertEqual(renew_pay.status_code, 201, renew_pay.data)
        with override_settings(MATIAS_INVOICE_EMISSION_ENABLED=False, MATIAS_SANDBOX_EMISSION_ENABLED=False):
            with self.captureOnCommitCallbacks(execute=True):
                ver_renew = self.client.post(
                    f"/api/subscription-payments/{renew_pay.data['id']}/verify/",
                    {
                        "decision": "confirm",
                        "paid_at": timezone.now().isoformat(),
                        "evidence_reference": "REF-NOFE-2",
                        "notes": "Renovación sin FE",
                    },
                    format="json",
                )
        self.assertEqual(ver_renew.status_code, 200, ver_renew.data)
        self.assertEqual(
            SalesInvoice.objects.filter(customer_snapshot__subscription_id=sub_no_fe.pk).count(), 0
        )

    def test_delete_subscription_with_usage_and_payments_archives_without_hard_delete(self):
        from apps.audit.models import AuditLog
        from apps.billing.models import DocumentUsageRecord, SubscriptionModuleBalance

        self.client.force_authenticate(self.admin)
        now = timezone.now()
        sub = Subscription.objects.create(
            tenant=self.tenant_fe,
            plan=self.plan,
            status=Subscription.Status.SUSPENDED,
            billing_cycle=Subscription.BillingCycle.MONTHLY,
            current_period_start=now - timedelta(days=5),
            current_period_end=now + timedelta(days=25),
            price_snapshot=Decimal("50000.00"),
            auto_renew=True,
            whatsapp_reminders_enabled=True,
        )
        balance = SubscriptionModuleBalance.objects.create(
            subscription=sub,
            tenant=self.tenant_fe,
            company_nit_snapshot=self.tenant_fe.nit,
            module=SubscriptionModuleBalance.Module.INVOICING,
            quota=100,
            committed_documents=100,
            consumed_documents=1,
            period_starts_at=sub.current_period_start,
            period_ends_at=sub.current_period_end,
            status=SubscriptionModuleBalance.Status.ACTIVE,
        )
        usage = DocumentUsageRecord.objects.create(
            balance=balance,
            tenant=self.tenant_fe,
            company_nit_snapshot=self.tenant_fe.nit,
            document_type="invoice",
            operation_identifier=f"archive-test-op-{sub.pk}",
            status=DocumentUsageRecord.Status.SUCCEEDED,
            quantity=1,
        )
        payment = SubscriptionPayment.objects.create(
            subscription=sub,
            period_start=sub.current_period_start,
            period_end=sub.current_period_end,
            payment_kind="initial",
            plan_name_snapshot=self.plan.name,
            amount=Decimal("50000.00"),
            currency="COP",
            payment_method="manual",
            status=SubscriptionPayment.Status.CONFIRMED,
            provider="manual",
            provider_reference="REF-ARCH-1",
            externally_verified_at=now,
            external_evidence={"source": "manual"},
            paid_at=now,
        )

        # Even with fiscal usage + confirmed payment, DELETE archives safely instead of returning 409.
        res = self.client.delete(f"/api/subscriptions/{sub.pk}/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["status"], Subscription.Status.ARCHIVED)

        sub.refresh_from_db()
        balance.refresh_from_db()
        self.assertEqual(sub.status, Subscription.Status.ARCHIVED)
        self.assertFalse(sub.auto_renew)
        self.assertFalse(sub.whatsapp_reminders_enabled)
        self.assertEqual(balance.status, SubscriptionModuleBalance.Status.CANCELED)
        self.assertTrue(DocumentUsageRecord.objects.filter(pk=usage.pk).exists())
        self.assertTrue(SubscriptionPayment.objects.filter(pk=payment.pk).exists())
        self.assertTrue(
            SubscriptionHistory.objects.filter(subscription=sub, action="archived", to_status=Subscription.Status.ARCHIVED).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(action="suscripcion_archivada", entity="Subscription", entity_id=sub.pk).exists()
        )

        # Hidden by default, visible when filtering status=archived.
        default_list = self.client.get("/api/subscriptions/")
        self.assertEqual(default_list.status_code, 200)
        self.assertNotIn(sub.pk, [row["id"] for row in default_list.data["results"]])

        archived_list = self.client.get("/api/subscriptions/?status=archived")
        self.assertEqual(archived_list.status_code, 200)
        self.assertIn(sub.pk, [row["id"] for row in archived_list.data["results"]])

        summary = self.client.get("/api/subscriptions/billing-summary/")
        self.assertEqual(summary.status_code, 200)
        self.assertEqual(summary.data["total_subscriptions"], 0)
        self.assertEqual(summary.data["archived_count"], 1)
        self.assertEqual(Decimal(summary.data["confirmed_payments_amount"]), Decimal("50000.00"))

    def test_portal_context_classifies_support_documents_by_latest_accepted_attempt(self):
        from datetime import date
        from apps.companies.models import Company
        from apps.contacts.models import CommercialContact
        from apps.suppliers.models import SupplierProfile
        from apps.support_documents.models import (
            SupportAdjustmentNote,
            SupportAdjustmentNoteEmissionAttempt,
            SupportDocument,
            SupportDocumentEmissionAttempt,
        )
        from apps.tenants.models import TenantUser

        owner = User.objects.create_user(
            email="portal-ds-test@example.com",
            password="StrongPassword123!",
            full_name="Portal Owner",
            admin_role=User.ROLE_COMPANY,
        )
        tenant = Tenant.objects.create(name="Portal DS Tenant", status=Tenant.Status.ACTIVE)
        TenantUser.objects.create(tenant=tenant, user=owner, role=TenantUser.Role.OWNER, is_active=True)
        company = Company.objects.create(
            tenant=tenant,
            owner_user=owner,
            environment="sandbox",
            legal_name="Empresa Portal DS SAS",
            nit="900333444",
            email="portal-ds@example.com",
            owner_first_name="Portal",
            owner_last_name="Owner",
            country_id="45",
            city_id="149",
            address="Calle 1 # 2-3",
            mobile="3001112233",
            local_status=Company.LOCAL_ACTIVE,
        )
        now = timezone.now()
        sub = Subscription.objects.create(
            tenant=tenant,
            plan=self.plan,
            status=Subscription.Status.ACTIVE,
            billing_cycle=Subscription.BillingCycle.MONTHLY,
            current_period_start=now - timedelta(days=5),
            current_period_end=now + timedelta(days=25),
            price_snapshot=Decimal("50000.00"),
            matias_assigned_documents=50,
            matias_consumed_documents=2,
            matias_sync_status="not_synced",
        )

        contact = CommercialContact.objects.create(
            tenant=tenant,
            contact_type=CommercialContact.TYPE_SUPPLIER,
            identity_document_id="7",
            company_name="Proveedor Test",
            dni="1063279307",
            email="prov@example.com",
        )
        supplier = SupplierProfile.objects.create(company=company, environment="sandbox", contact=contact)

        # 1. Real DS with repeated attempts (1 rejected, 2 accepted) -> counts as 1 real, NO duplication
        ds_real = SupportDocument.objects.create(
            company=company,
            environment="sandbox",
            supplier=supplier,
            operation_date=date.today(),
            status=SupportDocument.STATUS_VALIDATED,
            total_fiscal=Decimal("15000.00"),
        )
        SupportDocumentEmissionAttempt.objects.create(document=ds_real, attempt_number=1, status="rejected", simulated=False)
        SupportDocumentEmissionAttempt.objects.create(document=ds_real, attempt_number=2, status="accepted", simulated=False)

        # 2. Simulated DS -> excluded from real, counted in simulated_excluded_total
        ds_sim = SupportDocument.objects.create(
            company=company,
            environment="sandbox",
            supplier=supplier,
            operation_date=date.today(),
            status=SupportDocument.STATUS_VALIDATED,
            total_fiscal=Decimal("12000.00"),
        )
        SupportDocumentEmissionAttempt.objects.create(document=ds_sim, attempt_number=1, status="accepted", simulated=True)

        # 3. Validated DS with NO attempts -> NOT assumed real
        SupportDocument.objects.create(
            company=company,
            environment="sandbox",
            supplier=supplier,
            operation_date=date.today(),
            status=SupportDocument.STATUS_VALIDATED,
            total_fiscal=Decimal("9000.00"),
        )

        # 4. Real NAS (1 accepted simulated=False) + Simulated NAS (1 accepted simulated=True)
        na_real = SupportAdjustmentNote.objects.create(
            company=company,
            environment="sandbox",
            source_document=ds_real,
            discrepancy_description="Ajuste real",
            status=SupportDocument.STATUS_VALIDATED,
            total_fiscal=Decimal("15000.00"),
        )
        SupportAdjustmentNoteEmissionAttempt.objects.create(note=na_real, attempt_number=1, status="accepted", simulated=False)

        na_sim = SupportAdjustmentNote.objects.create(
            company=company,
            environment="sandbox",
            source_document=ds_sim,
            discrepancy_description="Ajuste simulado",
            status=SupportDocument.STATUS_VALIDATED,
            total_fiscal=Decimal("12000.00"),
        )
        SupportAdjustmentNoteEmissionAttempt.objects.create(note=na_sim, attempt_number=1, status="accepted", simulated=True)

        portal_client = APIClient()
        portal_client.force_authenticate(owner)
        res = portal_client.get("/api/auth/portal-context/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["active_company"]["id"], str(company.id))
        breakdown = res.data["subscription"]["quota"]["breakdown"]
        self.assertEqual(breakdown["ds_nas_total"], 2)
        self.assertEqual(breakdown["nuvvi_validated_total"], 2)
        self.assertEqual(breakdown["location_total_count"], 2)
        self.assertEqual(sum(row["count"] for row in breakdown["by_location"]), 2)
        self.assertEqual(breakdown["simulated_excluded_total"], 2)
        self.assertTrue(breakdown["reconciled"])

    def test_consumption_breakdown_by_location_matches_14_of_14_all_categories_and_tenant_isolation(self):
        import uuid
        from datetime import date
        from apps.companies.models import Company
        from apps.contacts.models import CommercialContact
        from apps.inventory.models import StorageLocation, Warehouse
        from apps.invoicing.models import ElectronicNote, SalesInvoice
        from apps.pos.models import PosEstablishment, PosRegister, PosReturn, PosSale, PosShift
        from apps.subscriptions.matias_quota_service import get_subscription_consumption_breakdown
        from apps.suppliers.models import SupplierProfile
        from apps.support_documents.models import (
            SupportAdjustmentNote,
            SupportAdjustmentNoteEmissionAttempt,
            SupportDocument,
            SupportDocumentEmissionAttempt,
        )

        owner = User.objects.create_user(email="bd14@example.com", password="StrongPassword123!", admin_role=User.ROLE_COMPANY)
        tenant = Tenant.objects.create(name="Tenant BD14", status=Tenant.Status.ACTIVE)
        other_tenant = Tenant.objects.create(name="Other BD14", status=Tenant.Status.ACTIVE)
        company = Company.objects.create(tenant=tenant, owner_user=owner, environment="sandbox", legal_name="QA BD14 SAS", nit="900141414", email="bd14@example.com")
        other_company = Company.objects.create(tenant=other_tenant, owner_user=owner, environment="sandbox", legal_name="OTRA BD14 SAS", nit="900999999", email="otra@example.com")
        now = timezone.now()
        sub = Subscription.objects.create(
            tenant=tenant, plan=self.plan, status=Subscription.Status.ACTIVE,
            billing_cycle=Subscription.BillingCycle.MONTHLY,
            current_period_start=now - timedelta(days=5), current_period_end=now + timedelta(days=25),
            price_snapshot=Decimal("50000.00"), matias_assigned_documents=50, matias_consumed_documents=14,
        )

        wh = Warehouse.objects.create(company=company, name="Principal", code="WH1")
        loc = StorageLocation.objects.create(company=company, warehouse=wh, name="Principal", code="LOC1")
        est = PosEstablishment.objects.create(company=company, name="Sede Norte", code="EST1", warehouse=wh, default_location=loc)
        reg = PosRegister.objects.create(company=company, establishment=est, location=loc, name="Caja 1", terminal_number="001")
        shift = PosShift.objects.create(company=company, register=reg, cashier=owner)

        # 3 FEV validados
        fev_objs = [
            SalesInvoice.objects.create(
                company=company, location=loc, environment="sandbox", status=SalesInvoice.STATUS_VALIDATED,
                customer_name="Cliente", customer_dni="222222222222", total=Decimal("10000.00"), created_by=owner,
            )
            for _ in range(3)
        ]
        # Otra empresa (otro tenant) NO debe contaminar el conteo
        SalesInvoice.objects.create(
            company=other_company, environment="sandbox", status=SalesInvoice.STATUS_VALIDATED,
            customer_name="Otro", customer_dni="222222222222", total=Decimal("99000.00"), created_by=owner,
        )

        # 3 Notas electrónicas validadas (2 con location, 1 heredada por source_invoice)
        en_objs = []
        for idx in range(3):
            en_objs.append(
                ElectronicNote.objects.create(
                    company=company, environment="sandbox", note_type=ElectronicNote.TYPE_CREDIT,
                    source_invoice=fev_objs[idx], source_invoice_number=f"FEV{idx+1}", source_invoice_cufe=f"c{idx}",
                    source_invoice_date=date.today(), location=loc if idx < 2 else None,
                    correction_code="1", correction_name="Dev", customer_name="Cliente", customer_dni="222222222222",
                    total=Decimal("2000.00"), status=ElectronicNote.STATUS_VALIDATED, created_by=owner,
                )
            )

        # 3 POS equivalentes aceptados
        pos_sales = [
            PosSale.objects.create(
                company=company, environment="sandbox", establishment=est, register=reg, shift=shift, cashier=owner,
                document_mode="pos_equivalent", fiscal_status=PosSale.FISCAL_ACCEPTED, total=Decimal("5000.00"),
            )
            for _ in range(3)
        ]

        # 2 Devoluciones POS independientes + 1 ligada a ElectronicNote (esta última NO debe duplicarse)
        for idx in range(2):
            PosReturn.objects.create(
                company=company, environment="sandbox", original_sale=pos_sales[idx], establishment=est, register=reg,
                shift=shift, cashier=owner, fiscal_status=PosSale.FISCAL_ACCEPTED, total=Decimal("1000.00"),
                idempotency_key=uuid.uuid4(),
            )
        PosReturn.objects.create(
            company=company, environment="sandbox", original_sale=pos_sales[2], establishment=est, register=reg,
            shift=shift, cashier=owner, electronic_note=en_objs[0], fiscal_status=PosSale.FISCAL_ACCEPTED,
            total=Decimal("1000.00"), idempotency_key=uuid.uuid4(),
        )

        # 2 DS reales + 1 DS simulado + 1 NAS real + 1 NAS simulada
        contact = CommercialContact.objects.create(tenant=tenant, contact_type=CommercialContact.TYPE_SUPPLIER, identity_document_id="7", company_name="Prov", dni="1234567")
        sup = SupplierProfile.objects.create(company=company, environment="sandbox", contact=contact)
        ds_real_list = []
        for idx in range(2):
            d = SupportDocument.objects.create(company=company, environment="sandbox", supplier=sup, operation_date=date.today(), status=SupportDocument.STATUS_VALIDATED, total_fiscal=Decimal("18000.00"), is_simulated=False)
            SupportDocumentEmissionAttempt.objects.create(document=d, attempt_number=1, status="accepted", simulated=False)
            ds_real_list.append(d)
        ds_sim = SupportDocument.objects.create(company=company, environment="sandbox", supplier=sup, operation_date=date.today(), status=SupportDocument.STATUS_VALIDATED, total_fiscal=Decimal("5000.00"), is_simulated=True)
        SupportDocumentEmissionAttempt.objects.create(document=ds_sim, attempt_number=1, status="accepted", simulated=True)

        na_real = SupportAdjustmentNote.objects.create(company=company, environment="sandbox", source_document=ds_real_list[0], discrepancy_description="Real", status=SupportDocument.STATUS_VALIDATED, total_fiscal=Decimal("18000.00"), is_simulated=False)
        SupportAdjustmentNoteEmissionAttempt.objects.create(note=na_real, attempt_number=1, status="accepted", simulated=False)
        na_sim = SupportAdjustmentNote.objects.create(company=company, environment="sandbox", source_document=ds_real_list[0], discrepancy_description="Sim", status=SupportDocument.STATUS_VALIDATED, total_fiscal=Decimal("5000.00"), is_simulated=True)
        SupportAdjustmentNoteEmissionAttempt.objects.create(note=na_sim, attempt_number=1, status="accepted", simulated=True)

        bd = get_subscription_consumption_breakdown(sub)
        self.assertEqual(bd["nuvvi_validated_total"], 14)
        self.assertEqual(bd["location_total_count"], 14)
        self.assertEqual(sum(r["count"] for r in bd["by_location"]), 14)
        self.assertEqual(bd["simulated_excluded_total"], 2)
        self.assertTrue(bd["reconciled"])
        by_loc = {r["location"]: r for r in bd["by_location"]}
        self.assertEqual(by_loc["Principal"]["count"], 6)
        self.assertEqual(by_loc["Principal"]["details"]["fev"], 3)
        self.assertEqual(by_loc["Principal"]["details"]["electronic_notes"], 3)
        self.assertEqual(by_loc["POS Sede Norte · Caja 1"]["count"], 5)
        self.assertEqual(by_loc["POS Sede Norte · Caja 1"]["details"]["pos_sales"], 3)
        self.assertEqual(by_loc["POS Sede Norte · Caja 1"]["details"]["pos_returns"], 2)
        self.assertEqual(by_loc["Compras (Documento soporte y notas de ajuste)"]["count"], 3)
        self.assertEqual(by_loc["Compras (Documento soporte y notas de ajuste)"]["details"]["support_documents"], 2)
        self.assertEqual(by_loc["Compras (Documento soporte y notas de ajuste)"]["details"]["adjustment_notes"], 1)
