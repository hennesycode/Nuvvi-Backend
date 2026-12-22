import calendar
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Sum
from django.utils import timezone

from .models import Subscription, SubscriptionAddon, SubscriptionHistory, SubscriptionPayment

GRACE_DAYS = 5


def add_billing_period(value, cycle, anchor_day=None):
    """Add calendar months, clamping to month end while retaining the anchor."""
    months = {"monthly": 1, "quarterly": 3, "semiannual": 6, "yearly": 12}.get(cycle)
    if months is None:
        raise ValidationError({"billing_cycle": "Ciclo de facturación no reconocido."})
    original_day = anchor_day or value.day
    month_index = value.year * 12 + value.month - 1 + months
    year, month = divmod(month_index, 12)
    month += 1
    day = min(original_day, calendar.monthrange(year, month)[1])
    if isinstance(value, datetime):
        return value.replace(year=year, month=month, day=day)
    return date(year, month, day)


def resolve_catalog_base_price(subscription, *, plan=None, bundle=None, cycle=None):
    """Return the current live catalog price for a plan/bundle renewal cycle, or None if quote-only."""
    from decimal import ROUND_HALF_UP

    target_bundle = bundle if bundle is not None else subscription.bundle
    target_plan = plan if plan is not None else (target_bundle.billing_plan if target_bundle else subscription.plan)
    if not target_bundle and not target_plan:
        return None
    target_cycle = cycle or subscription.billing_cycle
    monthly = target_bundle.monthly_price if target_bundle else target_plan.monthly_price
    yearly = target_bundle.yearly_price if target_bundle else target_plan.yearly_price
    multiplier = {
        Subscription.BillingCycle.MONTHLY: 1,
        Subscription.BillingCycle.QUARTERLY: 3,
        Subscription.BillingCycle.SEMIANNUAL: 6,
        Subscription.BillingCycle.YEARLY: 12,
    }.get(target_cycle, 1)

    if target_cycle == Subscription.BillingCycle.YEARLY and yearly is not None:
        base_price = yearly
    elif monthly is not None:
        base_price = monthly * multiplier
    else:
        return None

    disc = Decimal(str(subscription.discount_percent or "0"))
    if disc > 0:
        return (base_price * (Decimal("100") - disc) / Decimal("100")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    return Decimal(str(base_price)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def resolve_renewal_base_price(subscription):
    """Price for the upcoming renewal period: explicit pending_price > live catalog price > snapshot."""
    if subscription.pending_price is not None:
        return subscription.pending_price
    if subscription.pending_plan_id or subscription.pending_bundle_id:
        pending_price = resolve_catalog_base_price(
            subscription,
            plan=subscription.pending_plan,
            bundle=subscription.pending_bundle,
            cycle=subscription.pending_billing_cycle or subscription.billing_cycle,
        )
        if pending_price is not None:
            return pending_price
    live_catalog_price = resolve_catalog_base_price(subscription)
    if live_catalog_price is not None:
        return live_catalog_price
    return subscription.price_snapshot


def subscription_period_amount(subscription, period_start=None):
    period_start = period_start or subscription.current_period_start
    base_price = subscription.price_snapshot
    if (
        period_start is not None
        and subscription.planned_period_start is not None
        and period_start == subscription.planned_period_start
    ):
        # Future renewal always picks up the updated plan/bundle price (never alters current/past paid periods)
        base_price = resolve_renewal_base_price(subscription)
    addons = sum((addon.total_price for addon in subscription.addons.filter(
        is_active=True, status=SubscriptionAddon.Status.ACTIVE,
    ) if addon.billing_cycle == subscription.billing_cycle or
         (addon.billing_cycle == SubscriptionAddon.BillingCycle.ONE_TIME and period_start == subscription.current_period_start)), Decimal("0.00"))
    return base_price + addons


def confirmed_period_total(subscription, start, end):
    return subscription.payments.filter(
        status=SubscriptionPayment.Status.CONFIRMED,
        externally_verified_at__isnull=False,
        currency=subscription.currency,
    ).filter(
        # Old payment records without explicit allocation remain attributable to
        # the current commercial period only; new API records always snapshot it.
        period_start=start, period_end=end,
    ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")


def period_coverage_started_at(subscription, start, end):
    verified_at = subscription.payments.filter(
        status=SubscriptionPayment.Status.CONFIRMED,
        externally_verified_at__isnull=False,
        period_start=start,
        period_end=end,
        currency=subscription.currency,
    ).aggregate(latest=Max("externally_verified_at"))["latest"]
    if verified_at is None:
        return None
    return max(start, verified_at)


def subscription_access_covered(subscription, at=None):
    return subscription_has_paid_access_at(subscription, at=at)


def subscription_has_paid_access_at(subscription, at=None, company=None, module=None):
    """Shared billing contract: period status + company tenant + module + period payment coverage."""
    at = at or timezone.now()
    if subscription.status not in (Subscription.Status.ACTIVE, Subscription.Status.PAST_DUE):
        return False
    if company is not None and getattr(company, "tenant_id", None) != subscription.tenant_id:
        return False
    if module is not None:
        if module not in ("invoicing", "payroll") or module not in (subscription.limits_snapshot or {}):
            return False
        permissions = subscription.effective_permissions
        if permissions.get(f"module:{module}") is False:
            return False
    elif not (subscription.limits_snapshot or {}).keys() & {"invoicing", "payroll"}:
        return False
    if (subscription.planned_period_start and subscription.planned_period_end and
            subscription.planned_period_start <= at < subscription.planned_period_end + timedelta(days=GRACE_DAYS)):
        due = subscription_period_amount(subscription, subscription.planned_period_start)
        coverage_start = period_coverage_started_at(subscription, subscription.planned_period_start,
                                                    subscription.planned_period_end)
        return (coverage_start is not None and at >= coverage_start and
                confirmed_period_total(subscription, subscription.planned_period_start,
                                       subscription.planned_period_end) >= due)
    if not (subscription.current_period_start <= at < subscription.current_period_end + timedelta(days=GRACE_DAYS)):
        return False
    if at >= subscription.current_period_end and subscription.status != Subscription.Status.PAST_DUE:
        return False
    due = subscription_period_amount(subscription, subscription.current_period_start)
    coverage_start = period_coverage_started_at(subscription, subscription.current_period_start,
                                                subscription.current_period_end)
    return (coverage_start is not None and at >= coverage_start and
            confirmed_period_total(subscription, subscription.current_period_start, subscription.current_period_end) >= due)


def _activate_fully_paid_period(subscription, start, end, actor):
    if confirmed_period_total(subscription, start, end) != subscription_period_amount(subscription, start):
        return False
    is_planned = subscription.planned_period_start == start and subscription.planned_period_end == end
    if is_planned and timezone.now() < start:
        # Prepayment must not truncate the still-effective current period.
        previous = subscription.status
        subscription.status = Subscription.Status.ACTIVE
        subscription.save(update_fields=["status", "updated_at"])
        SubscriptionHistory.objects.create(subscription=subscription, actor=actor, action="renewal_paid_in_advance",
            from_status=previous, to_status=subscription.status,
            details={"period_start": start.isoformat(), "period_end": end.isoformat()})
        return True
    if is_planned:
        subscription.current_period_start, subscription.current_period_end = start, end
        subscription.planned_period_start = subscription.planned_period_end = None
        if subscription.pending_plan_id or subscription.pending_bundle_id:
            subscription.plan = subscription.pending_plan or subscription.pending_bundle.billing_plan
            subscription.bundle = subscription.pending_bundle
            subscription.billing_cycle = subscription.pending_billing_cycle or subscription.billing_cycle
            subscription.snapshot_current_plan(agreed_price=subscription.pending_price)
            subscription.pending_plan = subscription.pending_bundle = None
            subscription.pending_billing_cycle = ""
            subscription.pending_price = None
            subscription.pending_plan_snapshot = {}
        else:
            # Refresh current period snapshot to the new live catalog tariff for the new cycle
            live_price = subscription.pending_price if subscription.pending_price is not None else resolve_catalog_base_price(subscription)
            if live_price is not None:
                subscription.snapshot_current_plan(agreed_price=subscription.pending_price)
            subscription.pending_price = None
            subscription.pending_plan_snapshot = {}
    old = subscription.status
    subscription.status = Subscription.Status.ACTIVE
    subscription.save(update_fields=[
        "current_period_start", "current_period_end", "planned_period_start", "planned_period_end",
        "plan", "bundle", "billing_cycle", "plan_snapshot", "permissions_snapshot", "limits_snapshot", "price_snapshot",
        "pending_plan", "pending_bundle", "pending_billing_cycle", "pending_price", "pending_plan_snapshot",
        "status", "updated_at",
    ])
    SubscriptionHistory.objects.create(subscription=subscription, actor=actor, action="payment_coverage_activated",
        from_status=old, to_status=subscription.status,
        details={"period_start": start.isoformat(), "period_end": end.isoformat()})
    from .matias_quota_service import ensure_invoicing_module_balance, sync_subscription_quota

    if is_planned:
        try:
            sync_subscription_quota(subscription, actor=actor, strict=False)
        except ValidationError:
            pass
    ensure_invoicing_module_balance(subscription)

    # Auto-convert any matching open Lead(s) in /admin/prospectos when subscription activates
    try:
        from apps.leads.services import mark_matching_leads_converted

        tenant = subscription.tenant
        if tenant is not None:
            mark_matching_leads_converted(
                emails=[tenant.email or ""],
                document_numbers=[tenant.nit or ""],
                phones=[tenant.phone or ""],
                reason=f"Convertido automáticamente por activación de suscripción (#{subscription.id}).",
                metadata={
                    "source": "subscription_activated",
                    "subscription_id": subscription.id,
                    "plan_name": (subscription.plan_snapshot or {}).get("name") or "",
                },
                actor=actor,
            )
    except Exception:
        pass
    return True


@transaction.atomic
def schedule_auto_renewal(subscription, actor=None):
    """Schedule next period and create a PENDING renewal payment without activating access until verified."""
    if subscription.planned_period_start or subscription.status not in (
        Subscription.Status.ACTIVE,
        Subscription.Status.PAST_DUE,
    ):
        return None
    from .matias_quota_service import apply_renewal_rollover

    start = subscription.current_period_end
    anchor = subscription.billing_anchor_day or start.day
    target_cycle = subscription.pending_billing_cycle or subscription.billing_cycle
    end = add_billing_period(start, target_cycle, anchor)
    subscription.billing_anchor_day = anchor
    subscription.planned_period_start = start
    subscription.planned_period_end = end
    rollover = apply_renewal_rollover(subscription, start, refresh_from_matias=False)
    subscription.save(
        update_fields=[
            "billing_anchor_day",
            "planned_period_start",
            "planned_period_end",
            "rollover_documents",
            "rollover_expires_at",
            "updated_at",
        ]
    )
    amount_due = subscription_period_amount(subscription, start)
    plan_name = (
        (subscription.pending_plan_snapshot or {}).get("name")
        or (subscription.plan_snapshot or {}).get("name")
        or (subscription.plan.name if subscription.plan_id else "")
    )
    payment = SubscriptionPayment.objects.create(
        subscription=subscription,
        period_start=start,
        period_end=end,
        payment_kind="renewal",
        plan_name_snapshot=plan_name,
        amount=amount_due,
        currency=subscription.currency,
        payment_method="auto_renewal",
        status=SubscriptionPayment.Status.PENDING,
    )
    SubscriptionHistory.objects.create(
        subscription=subscription,
        actor=actor,
        action="auto_renewal_scheduled",
        from_status=subscription.status,
        to_status=subscription.status,
        details={
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "rollover_documents": rollover,
            "payment_id": payment.pk,
            "amount_due": str(amount_due),
        },
    )
    return payment


@transaction.atomic
def expire_due_subscriptions(now=None):
    """Reliable scheduler entrypoint; call periodically from an external scheduler."""
    at = now or timezone.now()
    changed = []
    subscriptions = Subscription.objects.select_for_update().filter(
        status__in=(Subscription.Status.PENDING, Subscription.Status.ACTIVE, Subscription.Status.PAST_DUE,
                    Subscription.Status.TRIALING), current_period_end__lte=at,
    )
    for subscription in subscriptions:
        if subscription.auto_renew and not subscription.planned_period_start and subscription.status in (
            Subscription.Status.ACTIVE,
            Subscription.Status.PAST_DUE,
        ):
            schedule_auto_renewal(subscription)
        if (subscription.planned_period_start and at >= subscription.planned_period_start and
                confirmed_period_total(subscription, subscription.planned_period_start,
                                       subscription.planned_period_end) >= subscription_period_amount(
                                           subscription, subscription.planned_period_start)):
            previous_start = subscription.current_period_start
            subscription.current_period_start = subscription.planned_period_start
            subscription.current_period_end = subscription.planned_period_end
            subscription.planned_period_start = subscription.planned_period_end = None
            if subscription.pending_plan_id or subscription.pending_bundle_id:
                subscription.plan = subscription.pending_plan or subscription.pending_bundle.billing_plan
                subscription.bundle = subscription.pending_bundle
                subscription.billing_cycle = subscription.pending_billing_cycle or subscription.billing_cycle
                subscription.snapshot_current_plan(agreed_price=subscription.pending_price)
                subscription.pending_plan = subscription.pending_bundle = None
                subscription.pending_billing_cycle = ""
                subscription.pending_price = None
                subscription.pending_plan_snapshot = {}
            elif resolve_catalog_base_price(subscription) is not None or subscription.pending_price is not None:
                subscription.snapshot_current_plan(agreed_price=subscription.pending_price)
                subscription.pending_price = None
                subscription.pending_plan_snapshot = {}
            subscription.status = Subscription.Status.ACTIVE
            subscription.save(update_fields=[
                "current_period_start", "current_period_end", "planned_period_start", "planned_period_end",
                "plan", "bundle", "billing_cycle", "plan_snapshot", "permissions_snapshot", "limits_snapshot", "price_snapshot",
                "pending_plan", "pending_bundle", "pending_billing_cycle", "pending_price", "pending_plan_snapshot",
                "status", "updated_at",
            ])
            SubscriptionHistory.objects.create(subscription=subscription, action="renewal_effective",
                from_status=Subscription.Status.ACTIVE, to_status=subscription.status,
                details={"previous_period_start": previous_start.isoformat(),
                         "period_start": subscription.current_period_start.isoformat(),
                         "period_end": subscription.current_period_end.isoformat()})
            continue
        if at >= subscription.current_period_end + timedelta(days=GRACE_DAYS):
            previous = subscription.status
            subscription.status = Subscription.Status.INACTIVE
            subscription.save(update_fields=["status", "updated_at"])
            SubscriptionHistory.objects.create(subscription=subscription, action="grace_expired",
                from_status=previous, to_status=subscription.status,
                details={"period_end": subscription.current_period_end.isoformat(), "at": at.isoformat()})
            changed.append(subscription.pk)
        elif subscription.status == Subscription.Status.ACTIVE:
            subscription.status = Subscription.Status.PAST_DUE
            subscription.save(update_fields=["status", "updated_at"])
            SubscriptionHistory.objects.create(subscription=subscription, action="past_due",
                from_status=Subscription.Status.ACTIVE, to_status=subscription.status)
    return changed


refresh_subscription_statuses = expire_due_subscriptions


def _dispatch_subscription_payment_invoice(payment_id, actor_id=None):
    """Dispara la creación/omisión de factura electrónica tras el commit del pago confirmado."""
    try:
        from django.contrib.auth import get_user_model
        from apps.invoicing.platform_issuer import create_subscription_invoice_for_payment

        payment = (
            SubscriptionPayment.objects.select_related("subscription", "subscription__tenant", "subscription__plan")
            .filter(pk=payment_id)
            .first()
        )
        if not payment:
            return None
        actor = get_user_model().objects.filter(pk=actor_id).first() if actor_id else None
        return create_subscription_invoice_for_payment(payment, auto_emit=True, actor=actor)
    except Exception:
        return None


@transaction.atomic
def record_external_payment_confirmation(*, payment_id, provider, provider_reference, evidence, actor=None):
    """Trusted integration confirmation. Manual confirmations use the same audited action."""
    if not provider or not provider_reference or not isinstance(evidence, dict) or not evidence:
        raise ValidationError("Se requiere proveedor, referencia y evidencia verificada.")
    payment = SubscriptionPayment.objects.select_for_update().select_related("subscription").get(pk=payment_id)
    if payment.status == SubscriptionPayment.Status.CONFIRMED:
        if payment.provider_reference == provider_reference:
            return payment
        raise ValidationError("El pago ya fue confirmado con otra referencia.")
    if payment.status != SubscriptionPayment.Status.PENDING:
        raise ValidationError("Solo se pueden confirmar pagos pendientes.")
    payment.provider = provider
    payment.provider_reference = provider_reference
    payment.external_evidence = evidence
    payment.externally_verified_at = timezone.now()
    payment.verified_by = actor
    payment.paid_at = payment.externally_verified_at
    payment.status = SubscriptionPayment.Status.CONFIRMED
    payment.full_clean()
    payment.save(update_fields=["provider", "provider_reference", "external_evidence", "externally_verified_at", "verified_by", "paid_at", "status"])
    SubscriptionHistory.objects.create(subscription=payment.subscription, actor=actor, action="payment_confirmed",
        details={"payment_id": payment.pk, "provider": provider, "provider_reference": provider_reference,
                 "externally_verified_at": payment.externally_verified_at.isoformat()})
    total = confirmed_period_total(payment.subscription, payment.period_start, payment.period_end)
    expected = subscription_period_amount(payment.subscription, payment.period_start)
    if total > expected:
        raise ValidationError("Los pagos confirmados exceden el total debido para este período.")
    if total == expected and (payment.period_start == payment.subscription.current_period_start or
                              payment.period_start == payment.subscription.planned_period_start):
        _activate_fully_paid_period(payment.subscription, payment.period_start, payment.period_end, actor)
    if (provider or "").lower() != "wompi":
        pid = payment.pk
        uid = actor.pk if actor and getattr(actor, "pk", None) else None
        transaction.on_commit(lambda pid=pid, uid=uid: _dispatch_subscription_payment_invoice(pid, uid))
    return payment


@transaction.atomic
def verify_manual_payment(*, payment_id, decision, paid_at, evidence_reference, notes, actor):
    if decision not in ("confirm", "reject"):
        raise ValidationError({"decision": "Usa confirm o reject."})
    if not actor or not actor.is_authenticated:
        raise ValidationError("Se requiere un actor autenticado.")
    if isinstance(paid_at, str):
        from django.utils.dateparse import parse_datetime
        paid_at = parse_datetime(paid_at)
    if paid_at is not None:
        if timezone.is_naive(paid_at):
            paid_at = timezone.make_aware(paid_at)
        paid_at = paid_at.astimezone(dt_timezone.utc)
        if paid_at > timezone.now():
            raise ValidationError({"paid_at": "La fecha de pago no puede estar en el futuro."})
    normalized_paid_at = paid_at.isoformat() if paid_at else None
    normalized_reference = str(evidence_reference or "").strip()
    normalized_notes = str(notes or "").strip()
    payment = SubscriptionPayment.objects.select_for_update().get(pk=payment_id)
    if payment.status != SubscriptionPayment.Status.PENDING:
        # Same request replay is idempotent; all other terminal changes conflict.
        previous = payment.external_evidence or {}
        request_snapshot = previous.get("manual_request", {})
        if request_snapshot == {"decision": decision, "evidence_reference": normalized_reference,
                                "notes": normalized_notes, "paid_at": normalized_paid_at}:
            return payment
        raise ValidationError("El pago ya fue procesado; no se puede cambiar la decisión.")
    if not normalized_reference or not normalized_notes:
        raise ValidationError("La decisión requiere referencia de evidencia y notas administrativas.")
    if decision == "confirm" and not paid_at:
        raise ValidationError({"paid_at": "Indica la fecha efectiva del pago verificado."})
    request_snapshot = {"decision": decision, "evidence_reference": normalized_reference,
                        "notes": normalized_notes, "paid_at": normalized_paid_at}
    payment.external_evidence = {"manual_decision": decision, "evidence_reference": normalized_reference,
                                 "notes": normalized_notes, "verified_by": actor.pk,
                                 "manual_request": request_snapshot}
    payment.provider = "manual"
    payment.provider_reference = normalized_reference
    payment.verified_by = actor
    payment.externally_verified_at = timezone.now()
    payment.paid_at = paid_at if decision == "confirm" else None
    payment.status = (SubscriptionPayment.Status.CONFIRMED if decision == "confirm"
                      else SubscriptionPayment.Status.FAILED)
    payment.full_clean()
    payment.save(update_fields=["external_evidence", "provider", "provider_reference", "verified_by",
                                "externally_verified_at", "paid_at", "status"])
    total = confirmed_period_total(payment.subscription, payment.period_start, payment.period_end)
    if decision == "confirm" and total > subscription_period_amount(payment.subscription, payment.period_start):
        raise ValidationError("Los pagos confirmados exceden el total debido para este período.")
    SubscriptionHistory.objects.create(subscription=payment.subscription, actor=actor,
        action="payment_manually_" + decision, details={"payment_id": payment.pk,
            "evidence_reference": normalized_reference, "notes": normalized_notes,
            "verified_at": payment.externally_verified_at.isoformat(),
            "paid_at": payment.paid_at.isoformat() if payment.paid_at else None})
    if decision == "confirm":
        # Reuse the exact-total activation behavior without exposing confirmation
        # through the generic payment-creation endpoint.
        sub = payment.subscription
        if payment.period_start in (sub.current_period_start, sub.planned_period_start):
            _activate_fully_paid_period(sub, payment.period_start, payment.period_end, actor)
        pid = payment.pk
        uid = actor.pk if actor and getattr(actor, "pk", None) else None
        transaction.on_commit(lambda pid=pid, uid=uid: _dispatch_subscription_payment_invoice(pid, uid))
    return payment


@transaction.atomic
def set_payment_terminal_status(*, payment_id, status, actor, reason):
    if status not in (SubscriptionPayment.Status.FAILED, SubscriptionPayment.Status.REFUNDED):
        raise ValidationError("Estado terminal no permitido.")
    if not reason or not str(reason).strip():
        raise ValidationError("Registra el motivo administrativo.")
    payment = SubscriptionPayment.objects.select_for_update().select_related("subscription").get(pk=payment_id)
    if status == SubscriptionPayment.Status.REFUNDED and payment.status != SubscriptionPayment.Status.CONFIRMED:
        raise ValidationError("Solo se puede reembolsar un pago confirmado.")
    if payment.status not in (SubscriptionPayment.Status.PENDING, SubscriptionPayment.Status.CONFIRMED):
        raise ValidationError("El pago ya está cerrado.")
    previous = payment.status
    payment.status = status
    payment.save(update_fields=["status"])
    SubscriptionHistory.objects.create(subscription=payment.subscription, actor=actor,
        action="payment_" + status, details={"payment_id": payment.pk, "from": previous, "reason": str(reason)})
    if status == SubscriptionPayment.Status.REFUNDED:
        sub = payment.subscription
        if not subscription_access_covered(sub):
            old = sub.status
            sub.status = Subscription.Status.PAST_DUE
            sub.save(update_fields=["status", "updated_at"])
            SubscriptionHistory.objects.create(subscription=sub, actor=actor, action="refund_coverage_lost",
                from_status=old, to_status=sub.status, details={"payment_id": payment.pk})
    return payment
