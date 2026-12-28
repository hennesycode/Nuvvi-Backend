from datetime import timedelta
from decimal import Decimal
from urllib.parse import quote

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.permissions import BasePermission

from apps.accounts.views import IsSuperAdmin
from apps.plans.models import Plan, PlanBundle
from apps.accounts.models import User
from .models import Subscription, SubscriptionAddon, SubscriptionHistory, SubscriptionPayment
from .serializers import SubscriptionAddonSerializer, SubscriptionPaymentSerializer, SubscriptionSerializer
from .services import (_dispatch_subscription_payment_invoice, add_billing_period, confirmed_period_total,
                       set_payment_terminal_status, subscription_period_amount, verify_manual_payment)
from .matias_quota_service import (apply_renewal_rollover, delete_client_matias_quota,
                                   fetch_client_matias_summary, fetch_software_house_pool_summary,
                                   sync_subscription_quota)


class FinanceOrSuperAdmin(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(user and user.is_authenticated and (user.is_superuser or user.admin_role in
                    (User.ROLE_SUPERADMIN, User.ROLE_FINANCE)))


class SubscriptionViewSet(viewsets.ModelViewSet):
    serializer_class = SubscriptionSerializer
    permission_classes = [IsAuthenticated, IsSuperAdmin]
    queryset = Subscription.objects.select_related("tenant", "plan", "bundle").prefetch_related(
        "addons", "payments", "history", "plan__plan_capabilities__capability"
    )
    filterset_fields = ("tenant", "plan", "bundle", "status", "billing_cycle", "requires_electronic_invoice")
    search_fields = ("tenant__name", "tenant__legal_name", "plan__name", "bundle__name")
    ordering_fields = ("created_at", "current_period_end", "price_snapshot")
    http_method_names = ["get", "post", "put", "patch", "delete", "head", "options"]

    def get_permissions(self):
        if self.action in ("list", "retrieve", "billing_summary", "matias_pool_summary"):
            return [IsAuthenticated(), FinanceOrSuperAdmin()]
        return [IsAuthenticated(), IsSuperAdmin()]

    def get_queryset(self):
        qs = super().get_queryset()
        query = self.request.query_params.get("search")
        if query:
            qs = qs.filter(Q(tenant__name__icontains=query) | Q(tenant__legal_name__icontains=query)
                           | Q(plan__name__icontains=query) | Q(bundle__name__icontains=query))
        for field in ("tenant", "status", "billing_cycle"):
            value = self.request.query_params.get(field)
            if value:
                qs = qs.filter(**{field: value})
        if (
            self.action == "list"
            and not self.request.query_params.get("status")
            and str(self.request.query_params.get("include_archived") or "").strip().lower() not in ("true", "1", "yes")
        ):
            qs = qs.exclude(status=Subscription.Status.ARCHIVED)
        einvoice_param = self.request.query_params.get("requires_electronic_invoice")
        if einvoice_param is not None and einvoice_param != "":
            normalized = str(einvoice_param).strip().lower()
            if normalized in ("true", "1", "yes"):
                qs = qs.filter(requires_electronic_invoice=True)
            elif normalized in ("false", "0", "no"):
                qs = qs.filter(requires_electronic_invoice=False)
        return qs

    def perform_create(self, serializer):
        tenant = serializer.validated_data["tenant"]
        existing = Subscription.objects.filter(tenant=tenant).exclude(
            status__in=[Subscription.Status.CANCELED, Subscription.Status.ARCHIVED, Subscription.Status.EXPIRED]
        )
        if existing.exists():
            raise ValidationError(
                {
                    "tenant": "Esta empresa ya tiene una suscripción registrada. Administra o cambia su plan desde el detalle de la suscripción."
                }
            )
        with transaction.atomic():
            obj = serializer.save()
            SubscriptionHistory.objects.create(subscription=obj, actor=self.request.user, action="created",
                to_status=obj.status, details={
                    "plan_snapshot": obj.plan_snapshot,
                    "price": str(obj.price_snapshot),
                    "requires_electronic_invoice": bool(obj.requires_electronic_invoice),
                })
            sync_subscription_quota(obj, actor=self.request.user, strict=False)
            from .matias_quota_service import ensure_invoicing_module_balance

            ensure_invoicing_module_balance(obj)

    def destroy(self, request, *args, **kwargs):
        from apps.audit.models import AuditLog
        from apps.audit.services import write_audit_log
        from apps.billing.models import DocumentUsageRecord, SubscriptionModuleBalance
        from apps.invoicing.models import SalesInvoice

        with transaction.atomic():
            sub = Subscription.objects.select_for_update().get(pk=self.get_object().pk)
            if sub.status == Subscription.Status.ARCHIVED:
                return Response(self.get_serializer(sub).data, status=status.HTTP_200_OK)

            previous_status = sub.status
            has_invoices = SalesInvoice.objects.filter(quota_balance__subscription=sub).exists()
            has_usage = DocumentUsageRecord.objects.filter(balance__subscription=sub).exists()
            has_payments = sub.payments.exists()

            sub.status = Subscription.Status.ARCHIVED
            sub.auto_renew = False
            sub.whatsapp_reminders_enabled = False
            sub.pending_plan = None
            sub.pending_bundle = None
            sub.pending_billing_cycle = ""
            sub.pending_price = None
            sub.pending_plan_snapshot = {}
            sub.planned_period_start = None
            sub.planned_period_end = None
            sub.save(
                update_fields=[
                    "status",
                    "auto_renew",
                    "whatsapp_reminders_enabled",
                    "pending_plan",
                    "pending_bundle",
                    "pending_billing_cycle",
                    "pending_price",
                    "pending_plan_snapshot",
                    "planned_period_start",
                    "planned_period_end",
                    "updated_at",
                ]
            )

            # Desactiva saldos y addons sin borrarlos para preservar FKs fiscales e historial.
            balances_canceled = SubscriptionModuleBalance.objects.filter(
                subscription=sub,
                status=SubscriptionModuleBalance.Status.ACTIVE,
            ).update(status=SubscriptionModuleBalance.Status.CANCELED)
            addons_canceled = SubscriptionAddon.objects.filter(
                subscription=sub,
                is_active=True,
            ).update(is_active=False, status=SubscriptionAddon.Status.CANCELED)

            reason = str(request.data.get("reason") or "Desactivada y archivada por administrador (sin borrado físico).")
            SubscriptionHistory.objects.create(
                subscription=sub,
                actor=request.user,
                action="archived",
                from_status=previous_status,
                to_status=Subscription.Status.ARCHIVED,
                details={
                    "reason": reason,
                    "method": "admin_archive",
                    "has_invoices": has_invoices,
                    "has_usage": has_usage,
                    "has_payments": has_payments,
                    "balances_canceled": balances_canceled,
                    "addons_canceled": addons_canceled,
                },
            )
            write_audit_log(
                request=request,
                actor=request.user,
                tenant=sub.tenant,
                action="suscripcion_archivada",
                entity="Subscription",
                entity_id=sub.pk,
                status=AuditLog.STATUS_SUCCESS,
                message=f"Suscripción #{sub.pk} desactivada y archivada por administrador (sin borrado físico).",
                metadata={
                    "subscription_id": sub.pk,
                    "previous_status": previous_status,
                    "has_invoices": has_invoices,
                    "has_usage": has_usage,
                    "has_payments": has_payments,
                    "balances_canceled": balances_canceled,
                    "addons_canceled": addons_canceled,
                },
            )
            return Response(self.get_serializer(sub).data, status=status.HTTP_200_OK)

    def perform_update(self, serializer):
        with transaction.atomic():
            previous_einvoice = bool(serializer.instance.requires_electronic_invoice)
            instance = serializer.save()
            details = {"fields": sorted(serializer.validated_data.keys())}
            if "requires_electronic_invoice" in serializer.validated_data:
                current_einvoice = bool(instance.requires_electronic_invoice)
                details["requires_electronic_invoice"] = current_einvoice
                details["requires_electronic_invoice_changed"] = previous_einvoice != current_einvoice
            SubscriptionHistory.objects.create(subscription=instance, actor=self.request.user, action="updated",
                from_status=instance.status, to_status=instance.status, details=details)

    @action(detail=True, methods=["post"])
    def transition(self, request, pk=None):
        allowed = {
            Subscription.Status.PENDING: {Subscription.Status.INACTIVE, Subscription.Status.ARCHIVED},
            Subscription.Status.TRIALING: {Subscription.Status.CANCELED, Subscription.Status.EXPIRED, Subscription.Status.ARCHIVED},
            Subscription.Status.ACTIVE: {Subscription.Status.PAST_DUE, Subscription.Status.SUSPENDED, Subscription.Status.CANCELED, Subscription.Status.EXPIRED, Subscription.Status.ARCHIVED},
            Subscription.Status.PAST_DUE: {Subscription.Status.SUSPENDED, Subscription.Status.CANCELED, Subscription.Status.EXPIRED, Subscription.Status.INACTIVE, Subscription.Status.ARCHIVED},
            Subscription.Status.INACTIVE: {Subscription.Status.ARCHIVED},
            Subscription.Status.ARCHIVED: set(),
            Subscription.Status.SUSPENDED: {Subscription.Status.ACTIVE, Subscription.Status.CANCELED, Subscription.Status.EXPIRED, Subscription.Status.ARCHIVED},
            Subscription.Status.CANCELED: {Subscription.Status.ARCHIVED},
            Subscription.Status.EXPIRED: {Subscription.Status.CANCELED, Subscription.Status.ARCHIVED},
        }
        target = request.data.get("status")
        if target not in Subscription.Status.values:
            raise ValidationError({"status": "Estado no reconocido."})
        with transaction.atomic():
            obj = get_object_or_404(self.get_queryset().select_for_update(), pk=pk)
            if target not in allowed[obj.status]:
                raise ValidationError({"status": f"Transición no permitida: {obj.status} → {target}."})
            if obj.status == Subscription.Status.SUSPENDED and target == Subscription.Status.ACTIVE:
                now = timezone.now()
                paid = confirmed_period_total(obj, obj.current_period_start, obj.current_period_end)
                due = subscription_period_amount(obj, obj.current_period_start)
                if obj.current_period_end <= now or paid < due:
                    raise ValidationError({"status": "Para reactivar una suscripción suspendida se requiere período vigente y pago confirmado."})
            previous = obj.status
            obj.status = target
            obj.save(update_fields=["status", "updated_at"])
            SubscriptionHistory.objects.create(subscription=obj, actor=request.user, action="transition",
                from_status=previous, to_status=target, details=request.data.get("reason", {}) if isinstance(request.data.get("reason", {}), dict) else {"reason": request.data["reason"]})
        return Response(self.get_serializer(obj).data)

    @action(detail=True, methods=["post"], url_path="whatsapp-reminder")
    def whatsapp_reminder(self, request, pk=None):
        obj = get_object_or_404(self.get_queryset(), pk=pk)
        raw_phone = str(request.data.get("phone") or obj.tenant.phone or "").strip()
        digits = "".join(ch for ch in raw_phone if ch.isdigit())
        if len(digits) == 10 and not digits.startswith("57"):
            digits = f"57{digits}"
        plan_name = (obj.plan_snapshot or {}).get("name") or obj.plan.name
        amount_due = subscription_period_amount(obj)
        due_str = obj.current_period_end.strftime("%d/%m/%Y")
        default_message = (
            f"Hola {obj.tenant.name}, te recordamos desde NUVVI que tu suscripción al plan "
            f"{plan_name} por ${amount_due:,.0f} {obj.currency} tiene vigencia hasta el {due_str}."
        )
        message = str(request.data.get("message") or default_message).strip()
        now = timezone.now()
        SubscriptionHistory.objects.create(
            subscription=obj,
            actor=request.user,
            action="whatsapp_reminder_sent",
            from_status=obj.status,
            to_status=obj.status,
            details={"phone": raw_phone or digits, "message": message},
        )
        whatsapp_url = f"https://wa.me/{digits}?text={quote(message)}" if digits else ""
        return Response({
            "subscription": obj.pk,
            "phone": raw_phone or digits,
            "message": message,
            "whatsapp_url": whatsapp_url,
            "logged_at": now.isoformat(),
        })

    @action(detail=False, methods=["get"], url_path="billing-summary")
    def billing_summary(self, request):
        now = timezone.now()
        soon_cutoff = now + timedelta(days=15)
        qs = Subscription.objects.exclude(status=Subscription.Status.ARCHIVED)
        archived_count = Subscription.objects.filter(status=Subscription.Status.ARCHIVED).count()
        active_subs = qs.filter(status=Subscription.Status.ACTIVE)
        mrr = Decimal("0.00")
        cycle_divisors = {
            Subscription.BillingCycle.MONTHLY: Decimal("1"),
            Subscription.BillingCycle.QUARTERLY: Decimal("3"),
            Subscription.BillingCycle.SEMIANNUAL: Decimal("6"),
            Subscription.BillingCycle.YEARLY: Decimal("12"),
        }
        for sub in active_subs.only("price_snapshot", "billing_cycle"):
            divisor = cycle_divisors.get(sub.billing_cycle, Decimal("1"))
            mrr += (sub.price_snapshot or Decimal("0.00")) / divisor
        pending_payments = SubscriptionPayment.objects.filter(
            status=SubscriptionPayment.Status.PENDING
        ).exclude(subscription__status=Subscription.Status.ARCHIVED)
        confirmed_payments = SubscriptionPayment.objects.filter(status=SubscriptionPayment.Status.CONFIRMED)
        einvoice_confirmed_amount = (
            confirmed_payments.filter(subscription__requires_electronic_invoice=True).aggregate(total=Sum("amount"))["total"]
            or Decimal("0.00")
        )
        non_einvoice_confirmed_amount = (
            confirmed_payments.filter(subscription__requires_electronic_invoice=False).aggregate(total=Sum("amount"))["total"]
            or Decimal("0.00")
        )
        return Response({
            "total_subscriptions": qs.count(),
            "archived_count": archived_count,
            "active_count": active_subs.count(),
            "pending_count": qs.filter(status=Subscription.Status.PENDING).count(),
            "past_due_count": qs.filter(status=Subscription.Status.PAST_DUE).count(),
            "suspended_count": qs.filter(status=Subscription.Status.SUSPENDED).count(),
            "expiring_soon_count": qs.filter(
                status__in=(Subscription.Status.ACTIVE, Subscription.Status.PAST_DUE),
                current_period_end__lte=soon_cutoff,
                current_period_end__gte=now,
            ).count(),
            "pending_payments_count": pending_payments.count(),
            "pending_payments_amount": str(pending_payments.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")),
            "confirmed_payments_amount": str(confirmed_payments.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")),
            "mrr_estimate": str(mrr.quantize(Decimal("0.01"))),
            "electronic_invoice_subscriptions_count": qs.filter(requires_electronic_invoice=True).count(),
            "non_electronic_invoice_subscriptions_count": qs.filter(requires_electronic_invoice=False).count(),
            "electronic_invoice_confirmed_amount": str(einvoice_confirmed_amount),
            "non_electronic_invoice_confirmed_amount": str(non_einvoice_confirmed_amount),
            "electronic_invoice_pending_count": pending_payments.filter(subscription__requires_electronic_invoice=True).count(),
            "non_electronic_invoice_pending_count": pending_payments.filter(subscription__requires_electronic_invoice=False).count(),
        })

    @action(detail=True, methods=["post"], url_path="renew")
    def renew(self, request, pk=None):
        with transaction.atomic():
            obj = get_object_or_404(self.get_queryset().select_for_update(), pk=pk)
            if obj.status in (Subscription.Status.CANCELED, Subscription.Status.SUSPENDED,
                              Subscription.Status.ARCHIVED):
                raise ValidationError("No se puede renovar una suscripción cancelada o suspendida.")
            if obj.planned_period_start:
                raise ValidationError("Ya existe una renovación planificada.")
            start = obj.current_period_end
            anchor = obj.billing_anchor_day or start.day
            end = add_billing_period(start, obj.billing_cycle, anchor)
            obj.billing_anchor_day = anchor
            obj.planned_period_start, obj.planned_period_end = start, end
            rollover = apply_renewal_rollover(obj, start)
            obj.save(update_fields=[
                "billing_anchor_day", "planned_period_start", "planned_period_end",
                "rollover_documents", "rollover_expires_at", "updated_at",
            ])
            SubscriptionHistory.objects.create(subscription=obj, actor=request.user, action="renewal_planned",
                from_status=obj.status, to_status=obj.status, details={"period_start": start.isoformat(), "period_end": end.isoformat(),
                    "rollover_documents": rollover, "amount_due": str(subscription_period_amount(obj, start))})
        return Response(self.get_serializer(obj).data)

    @action(detail=True, methods=["post"], url_path="whatsapp-reminder")
    def whatsapp_reminder(self, request, pk=None):
        obj = get_object_or_404(self.get_queryset(), pk=pk)
        raw_phone = str(request.data.get("phone") or obj.tenant.phone or "").strip()
        digits = "".join(ch for ch in raw_phone if ch.isdigit())
        if len(digits) == 10 and not digits.startswith("57"):
            digits = f"57{digits}"
        plan_name = (obj.plan_snapshot or {}).get("name") or obj.plan.name
        amount_due = subscription_period_amount(obj)
        due_str = obj.current_period_end.strftime("%d/%m/%Y")
        default_message = (
            f"Hola {obj.tenant.name}, te recordamos desde NUVVI que tu suscripción al plan "
            f"{plan_name} por ${amount_due:,.0f} {obj.currency} tiene vigencia hasta el {due_str}."
        )
        message = str(request.data.get("message") or default_message).strip()
        now = timezone.now()
        SubscriptionHistory.objects.create(
            subscription=obj,
            actor=request.user,
            action="whatsapp_reminder_sent",
            from_status=obj.status,
            to_status=obj.status,
            details={"phone": raw_phone or digits, "message": message},
        )
        whatsapp_url = f"https://wa.me/{digits}?text={quote(message)}" if digits else ""
        return Response({
            "subscription": obj.pk,
            "phone": raw_phone or digits,
            "message": message,
            "whatsapp_url": whatsapp_url,
            "logged_at": now.isoformat(),
        })

    @action(detail=False, methods=["get"], url_path="billing-summary")
    def billing_summary(self, request):
        now = timezone.now()
        soon_cutoff = now + timedelta(days=15)
        qs = Subscription.objects.exclude(status=Subscription.Status.ARCHIVED)
        archived_count = Subscription.objects.filter(status=Subscription.Status.ARCHIVED).count()
        active_subs = qs.filter(status=Subscription.Status.ACTIVE)
        mrr = Decimal("0.00")
        cycle_divisors = {
            Subscription.BillingCycle.MONTHLY: Decimal("1"),
            Subscription.BillingCycle.QUARTERLY: Decimal("3"),
            Subscription.BillingCycle.SEMIANNUAL: Decimal("6"),
            Subscription.BillingCycle.YEARLY: Decimal("12"),
        }
        for sub in active_subs.only("price_snapshot", "billing_cycle"):
            divisor = cycle_divisors.get(sub.billing_cycle, Decimal("1"))
            mrr += (sub.price_snapshot or Decimal("0.00")) / divisor
        pending_payments = SubscriptionPayment.objects.filter(
            status=SubscriptionPayment.Status.PENDING
        ).exclude(subscription__status=Subscription.Status.ARCHIVED)
        confirmed_payments = SubscriptionPayment.objects.filter(status=SubscriptionPayment.Status.CONFIRMED)
        einvoice_confirmed_amount = (
            confirmed_payments.filter(subscription__requires_electronic_invoice=True).aggregate(total=Sum("amount"))["total"]
            or Decimal("0.00")
        )
        non_einvoice_confirmed_amount = (
            confirmed_payments.filter(subscription__requires_electronic_invoice=False).aggregate(total=Sum("amount"))["total"]
            or Decimal("0.00")
        )
        return Response({
            "total_subscriptions": qs.count(),
            "archived_count": archived_count,
            "active_count": active_subs.count(),
            "pending_count": qs.filter(status=Subscription.Status.PENDING).count(),
            "past_due_count": qs.filter(status=Subscription.Status.PAST_DUE).count(),
            "suspended_count": qs.filter(status=Subscription.Status.SUSPENDED).count(),
            "expiring_soon_count": qs.filter(
                status__in=(Subscription.Status.ACTIVE, Subscription.Status.PAST_DUE),
                current_period_end__lte=soon_cutoff,
                current_period_end__gte=now,
            ).count(),
            "pending_payments_count": pending_payments.count(),
            "pending_payments_amount": str(pending_payments.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")),
            "confirmed_payments_amount": str(confirmed_payments.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")),
            "mrr_estimate": str(mrr.quantize(Decimal("0.01"))),
            "electronic_invoice_subscriptions_count": qs.filter(requires_electronic_invoice=True).count(),
            "non_electronic_invoice_subscriptions_count": qs.filter(requires_electronic_invoice=False).count(),
            "electronic_invoice_confirmed_amount": str(einvoice_confirmed_amount),
            "non_electronic_invoice_confirmed_amount": str(non_einvoice_confirmed_amount),
            "electronic_invoice_pending_count": pending_payments.filter(subscription__requires_electronic_invoice=True).count(),
            "non_electronic_invoice_pending_count": pending_payments.filter(subscription__requires_electronic_invoice=False).count(),
        })

    @action(detail=True, methods=["post"], url_path="change-plan")
    def change_plan(self, request, pk=None):
        plan_id, bundle_id = request.data.get("plan"), request.data.get("bundle")
        if bool(plan_id) == bool(bundle_id):
            raise ValidationError("Indica exactamente uno de plan o bundle.")
        with transaction.atomic():
            obj = get_object_or_404(self.get_queryset().select_for_update(), pk=pk)
            previous = obj.plan_snapshot
            agreed_price = request.data.get("agreed_price")
            next_cycle = request.data.get("billing_cycle", obj.billing_cycle)
            effective_mode = request.data.get("effective_mode", "immediate")
            if next_cycle not in Subscription.BillingCycle.values:
                raise ValidationError({"billing_cycle": "Ciclo de facturación no reconocido."})
            if bundle_id:
                target_bundle = PlanBundle.objects.select_related("billing_plan", "payroll_plan").get(pk=bundle_id)
                if not target_bundle.is_active:
                    raise ValidationError("El combo no está activo.")
                target_plan = target_bundle.billing_plan
            else:
                target_plan = Plan.objects.get(pk=plan_id)
                if not target_plan.is_active:
                    raise ValidationError("El plan no está activo.")
                target_bundle = None
            from decimal import Decimal, InvalidOperation
            if agreed_price is not None:
                try:
                    agreed_price = Decimal(str(agreed_price))
                except (InvalidOperation, TypeError, ValueError):
                    raise ValidationError({"agreed_price": "Indica un precio acordado válido."})
                if agreed_price < 0:
                    raise ValidationError({"agreed_price": "El precio acordado no puede ser negativo."})

            if effective_mode == "next_period" and obj.status in (Subscription.Status.ACTIVE, Subscription.Status.PAST_DUE):
                # Preserve the current active period and all existing payments untouched;
                # stage the new plan/rate for the next period.
                preview = Subscription(
                    tenant=obj.tenant,
                    plan=target_plan,
                    bundle=target_bundle,
                    billing_cycle=next_cycle,
                    currency=obj.currency,
                )
                try:
                    preview.snapshot_current_plan(agreed_price=agreed_price)
                except DjangoValidationError as exc:
                    raise ValidationError(str(exc)) from exc
                obj.pending_plan = target_plan
                obj.pending_bundle = target_bundle
                obj.pending_billing_cycle = next_cycle
                obj.pending_price = preview.price_snapshot
                obj.pending_plan_snapshot = preview.plan_snapshot
                obj.save(update_fields=[
                    "pending_plan", "pending_bundle", "pending_billing_cycle",
                    "pending_price", "pending_plan_snapshot", "updated_at",
                ])
                SubscriptionHistory.objects.create(
                    subscription=obj,
                    actor=request.user,
                    action="plan_change_scheduled",
                    from_status=obj.status,
                    to_status=obj.status,
                    details={
                        "from": previous,
                        "to": preview.plan_snapshot,
                        "previous_price": str(previous.get("price", "")),
                        "price": str(preview.price_snapshot),
                    },
                )
                return Response(self.get_serializer(obj).data)

            from apps.billing.models import SubscriptionModuleBalance
            from .matias_quota_service import ensure_invoicing_module_balance
            from .services import add_billing_period

            now = timezone.now()
            active_balances = list(
                SubscriptionModuleBalance.objects.select_for_update().filter(
                    subscription=obj,
                    module=SubscriptionModuleBalance.Module.INVOICING,
                    status=SubscriptionModuleBalance.Status.ACTIVE,
                )
            )
            if obj.matias_sync_status == "synced":
                unused_docs = max(0, int(obj.matias_assigned_documents or 0) - int(obj.matias_consumed_documents or 0))
                consumed_docs = int(obj.matias_consumed_documents or 0)
            elif active_balances:
                unused_docs = sum(max(0, int(b.quota or 0) - int(b.consumed_documents or 0)) for b in active_balances)
                consumed_docs = sum(int(b.consumed_documents or 0) for b in active_balances)
            else:
                unused_docs = max(0, int(obj.matias_assigned_documents or 0) - int(obj.matias_consumed_documents or 0))
                consumed_docs = int(obj.matias_consumed_documents or 0)

            obj.billing_cycle = next_cycle
            obj.bundle, obj.plan = target_bundle, target_plan
            obj.pending_plan = obj.pending_bundle = None
            obj.pending_billing_cycle = ""
            obj.pending_price = None
            obj.pending_plan_snapshot = {}
            obj.current_period_start = now
            obj.current_period_end = add_billing_period(now, next_cycle, obj.billing_anchor_day)
            obj.planned_period_start = None
            obj.planned_period_end = None
            try:
                obj.snapshot_current_plan(agreed_price=agreed_price)
            except DjangoValidationError as exc:
                raise ValidationError(str(exc)) from exc

            new_plan_docs = int(
                (obj.limits_snapshot or {}).get("annual_document_quota")
                or (obj.limits_snapshot or {}).get("documents_quota")
                or getattr(target_plan, "annual_document_quota", 0)
                or 0
            )
            # Reemplazar (no sumar al rollover anterior) con los documentos realmente disponibles del plan previo.
            obj.rollover_documents = unused_docs
            obj.rollover_expires_at = obj.current_period_end if unused_docs > 0 else None
            total_new_quota = new_plan_docs + unused_docs
            obj.matias_assigned_documents = total_new_quota

            previous_status = obj.status
            if obj.price_snapshot and obj.price_snapshot > 0:
                obj.status = Subscription.Status.PENDING

            obj.save(update_fields=[
                "plan", "bundle", "billing_cycle", "plan_snapshot",
                "permissions_snapshot", "limits_snapshot", "price_snapshot",
                "current_period_start", "current_period_end",
                "planned_period_start", "planned_period_end",
                "pending_plan", "pending_bundle", "pending_billing_cycle",
                "pending_price", "pending_plan_snapshot",
                "rollover_documents", "rollover_expires_at", "matias_assigned_documents",
                "status", "updated_at",
            ])
            if active_balances:
                for bal in active_balances:
                    bal.quota = max(int(bal.consumed_documents or 0), new_plan_docs + unused_docs + int(bal.consumed_documents or 0))
                    bal.period_starts_at = obj.current_period_start
                    bal.period_ends_at = obj.current_period_end
                    bal.save(update_fields=["quota", "period_starts_at", "period_ends_at", "updated_at"])
            else:
                ensure_invoicing_module_balance(obj)
                for bal in SubscriptionModuleBalance.objects.filter(
                    subscription=obj, module=SubscriptionModuleBalance.Module.INVOICING, status=SubscriptionModuleBalance.Status.ACTIVE
                ):
                    if unused_docs > 0:
                        bal.quota = int(bal.quota or 0) + unused_docs
                        bal.save(update_fields=["quota", "updated_at"])

            # Limpiar cobros pendientes previos y generar el cobro pendiente del nuevo plan.
            obj.payments.filter(status=SubscriptionPayment.Status.PENDING).delete()
            created_payment = None
            if obj.price_snapshot and obj.price_snapshot > 0:
                created_payment = SubscriptionPayment.objects.create(
                    subscription=obj,
                    period_start=obj.current_period_start,
                    period_end=obj.current_period_end,
                    payment_kind="initial",
                    plan_name_snapshot=(obj.plan_snapshot or {}).get("name") or target_plan.name,
                    amount=obj.price_snapshot,
                    currency=obj.currency,
                    payment_method="manual",
                    status=SubscriptionPayment.Status.PENDING,
                )

            SubscriptionHistory.objects.create(
                subscription=obj,
                actor=request.user,
                action="plan_changed",
                from_status=previous_status,
                to_status=obj.status,
                details={
                    "effective_mode": "immediate",
                    "from": previous,
                    "to": obj.plan_snapshot,
                    "previous_price": str(previous.get("price", "")),
                    "price": str(obj.price_snapshot),
                    "accumulated_documents": unused_docs,
                    "new_plan_documents": new_plan_docs,
                    "pending_payment_id": created_payment.pk if created_payment else None,
                },
            )
            if obj.matias_sync_status == "synced":
                sync_subscription_quota(obj, actor=request.user, strict=False)
        return Response(self.get_serializer(obj).data)

    @action(detail=True, methods=["post"], url_path="grant-documents")
    def grant_documents(self, request, pk=None):
        from datetime import datetime, timedelta
        from decimal import Decimal, InvalidOperation
        from apps.billing.models import SubscriptionModuleBalance
        from .matias_quota_service import ensure_invoicing_module_balance

        try:
            documents_count = int(request.data.get("documents_count") or 0)
        except (TypeError, ValueError):
            raise ValidationError({"documents_count": "Indica una cantidad válida de documentos."})
        if documents_count < 1 or documents_count > 100000:
            raise ValidationError({"documents_count": "La cantidad debe estar entre 1 y 100.000 documentos."})

        reason = " ".join(str(request.data.get("reason") or "").split())
        if len(reason) < 3:
            raise ValidationError({"reason": "Indica el motivo por el cual se agregan los documentos (mínimo 3 caracteres)."})

        validity_preset = str(request.data.get("validity_preset") or "current_period").strip()
        now = timezone.now()
        if validity_preset == "1_month":
            valid_until = now + timedelta(days=30)
        elif validity_preset == "3_months":
            valid_until = now + timedelta(days=90)
        elif validity_preset == "1_year":
            valid_until = now + timedelta(days=365)
        elif validity_preset == "custom":
            raw_exp = str(request.data.get("expires_at") or "").strip()
            if not raw_exp:
                raise ValidationError({"expires_at": "Selecciona una fecha de vencimiento personalizada."})
            try:
                parsed = datetime.fromisoformat(raw_exp.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = timezone.make_aware(parsed)
                valid_until = parsed
            except ValueError as exc:
                raise ValidationError({"expires_at": "Fecha de vencimiento inválida."}) from exc
            if valid_until <= now:
                raise ValidationError({"expires_at": "La fecha de vencimiento debe ser futura."})
        else:
            validity_preset = "current_period"
            valid_until = None

        paid = bool(request.data.get("paid", False))
        amount = Decimal("0.00")
        if paid:
            try:
                amount = Decimal(str(request.data.get("amount") or "0")).quantize(Decimal("0.01"))
            except (InvalidOperation, TypeError, ValueError):
                raise ValidationError({"amount": "Indica un monto válido."})
            if amount <= 0:
                raise ValidationError({"amount": "Si el paquete fue pagado, el monto debe ser mayor a 0."})

        payment_method = str(request.data.get("payment_method") or "manual").strip()[:40]
        provider_reference = str(request.data.get("provider_reference") or "").strip()[:160]

        with transaction.atomic():
            obj = get_object_or_404(self.get_queryset().select_for_update(), pk=pk)
            target_end = valid_until or obj.current_period_end
            ensure_invoicing_module_balance(obj)
            balances = list(
                SubscriptionModuleBalance.objects.select_for_update().filter(
                    subscription=obj,
                    module=SubscriptionModuleBalance.Module.INVOICING,
                    status=SubscriptionModuleBalance.Status.ACTIVE,
                )
            )
            for bal in balances:
                bal.quota = int(bal.quota or 0) + documents_count
                if target_end and target_end > bal.period_ends_at:
                    bal.period_ends_at = target_end
                bal.save(update_fields=["quota", "period_ends_at", "updated_at"])

            obj.matias_assigned_documents = int(obj.matias_assigned_documents or 0) + documents_count
            obj.rollover_documents = int(obj.rollover_documents or 0) + documents_count
            obj.rollover_expires_at = target_end
            if target_end and target_end > obj.current_period_end:
                obj.current_period_end = target_end
            obj.save(
                update_fields=[
                    "matias_assigned_documents",
                    "rollover_documents",
                    "rollover_expires_at",
                    "current_period_end",
                    "updated_at",
                ]
            )

            payment_id = None
            if paid and amount > 0:
                payment = SubscriptionPayment.objects.create(
                    subscription=obj,
                    period_start=now,
                    period_end=target_end,
                    payment_kind="partial",
                    plan_name_snapshot=f"+{documents_count} docs · {reason}"[:255],
                    amount=amount,
                    currency=obj.currency,
                    payment_method=payment_method,
                    status=SubscriptionPayment.Status.CONFIRMED,
                    provider_reference=provider_reference,
                    external_evidence={
                        "kind": "document_topup",
                        "documents_count": documents_count,
                        "reason": reason,
                        "validity_preset": validity_preset,
                        "valid_until": target_end.isoformat() if target_end else None,
                    },
                    paid_at=now,
                    verified_by=request.user,
                    externally_verified_at=now,
                )
                payment_id = payment.pk
                uid = request.user.pk
                transaction.on_commit(lambda pid=payment_id, uid=uid: _dispatch_subscription_payment_invoice(pid, uid))

            SubscriptionHistory.objects.create(
                subscription=obj,
                actor=request.user,
                action="documents_granted",
                from_status=obj.status,
                to_status=obj.status,
                details={
                    "documents_added": documents_count,
                    "reason": reason,
                    "validity_preset": validity_preset,
                    "valid_until": target_end.isoformat() if target_end else None,
                    "paid": paid,
                    "amount": str(amount),
                    "payment_method": payment_method if paid else None,
                    "reference": provider_reference or None,
                    "payment_id": payment_id,
                },
            )
        return Response(self.get_serializer(obj).data)

    @action(detail=True, methods=["get", "post", "delete"], url_path="matias-quota")
    def matias_quota(self, request, pk=None):
        obj = get_object_or_404(self.get_queryset(), pk=pk)
        if request.method == "GET":
            summary = fetch_client_matias_summary(obj)
            return Response(summary)
        if request.method == "DELETE":
            result = delete_client_matias_quota(obj, actor=request.user)
            return Response({"result": result, "subscription": self.get_serializer(obj).data})
        result = sync_subscription_quota(obj, actor=request.user, strict=True)
        return Response({"result": result, "subscription": self.get_serializer(obj).data})

    @action(detail=False, methods=["get"], url_path="matias-pool-summary")
    def matias_pool_summary(self, request):
        environment = request.query_params.get("environment", "sandbox")
        return Response(fetch_software_house_pool_summary(environment=environment))

    @action(detail=True, methods=["post"], url_path="whatsapp-reminder")
    def whatsapp_reminder(self, request, pk=None):
        obj = get_object_or_404(self.get_queryset(), pk=pk)
        raw_phone = str(request.data.get("phone") or obj.tenant.phone or "").strip()
        digits = "".join(ch for ch in raw_phone if ch.isdigit())
        if len(digits) == 10 and not digits.startswith("57"):
            digits = f"57{digits}"
        plan_name = (obj.plan_snapshot or {}).get("name") or obj.plan.name
        amount_due = subscription_period_amount(obj)
        due_str = obj.current_period_end.strftime("%d/%m/%Y")
        default_message = (
            f"Hola {obj.tenant.name}, te recordamos desde NUVVI que tu suscripción al plan "
            f"{plan_name} por ${amount_due:,.0f} {obj.currency} tiene vigencia hasta el {due_str}."
        )
        message = str(request.data.get("message") or default_message).strip()
        now = timezone.now()
        SubscriptionHistory.objects.create(
            subscription=obj,
            actor=request.user,
            action="whatsapp_reminder_sent",
            from_status=obj.status,
            to_status=obj.status,
            details={"phone": raw_phone or digits, "message": message},
        )
        whatsapp_url = f"https://wa.me/{digits}?text={quote(message)}" if digits else ""
        return Response({
            "subscription": obj.pk,
            "phone": raw_phone or digits,
            "message": message,
            "whatsapp_url": whatsapp_url,
            "logged_at": now.isoformat(),
        })

    @action(detail=False, methods=["get"], url_path="billing-summary")
    def billing_summary(self, request):
        now = timezone.now()
        soon_cutoff = now + timedelta(days=15)
        qs = Subscription.objects.exclude(status=Subscription.Status.ARCHIVED)
        archived_count = Subscription.objects.filter(status=Subscription.Status.ARCHIVED).count()
        active_subs = qs.filter(status=Subscription.Status.ACTIVE)
        mrr = Decimal("0.00")
        cycle_divisors = {
            Subscription.BillingCycle.MONTHLY: Decimal("1"),
            Subscription.BillingCycle.QUARTERLY: Decimal("3"),
            Subscription.BillingCycle.SEMIANNUAL: Decimal("6"),
            Subscription.BillingCycle.YEARLY: Decimal("12"),
        }
        for sub in active_subs.only("price_snapshot", "billing_cycle"):
            divisor = cycle_divisors.get(sub.billing_cycle, Decimal("1"))
            mrr += (sub.price_snapshot or Decimal("0.00")) / divisor
        pending_payments = SubscriptionPayment.objects.filter(
            status=SubscriptionPayment.Status.PENDING
        ).exclude(subscription__status=Subscription.Status.ARCHIVED)
        confirmed_payments = SubscriptionPayment.objects.filter(status=SubscriptionPayment.Status.CONFIRMED)
        einvoice_confirmed_amount = (
            confirmed_payments.filter(subscription__requires_electronic_invoice=True).aggregate(total=Sum("amount"))["total"]
            or Decimal("0.00")
        )
        non_einvoice_confirmed_amount = (
            confirmed_payments.filter(subscription__requires_electronic_invoice=False).aggregate(total=Sum("amount"))["total"]
            or Decimal("0.00")
        )
        return Response({
            "total_subscriptions": qs.count(),
            "archived_count": archived_count,
            "active_count": active_subs.count(),
            "pending_count": qs.filter(status=Subscription.Status.PENDING).count(),
            "past_due_count": qs.filter(status=Subscription.Status.PAST_DUE).count(),
            "suspended_count": qs.filter(status=Subscription.Status.SUSPENDED).count(),
            "expiring_soon_count": qs.filter(
                status__in=(Subscription.Status.ACTIVE, Subscription.Status.PAST_DUE),
                current_period_end__lte=soon_cutoff,
                current_period_end__gte=now,
            ).count(),
            "pending_payments_count": pending_payments.count(),
            "pending_payments_amount": str(pending_payments.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")),
            "confirmed_payments_amount": str(confirmed_payments.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")),
            "mrr_estimate": str(mrr.quantize(Decimal("0.01"))),
            "electronic_invoice_subscriptions_count": qs.filter(requires_electronic_invoice=True).count(),
            "non_electronic_invoice_subscriptions_count": qs.filter(requires_electronic_invoice=False).count(),
            "electronic_invoice_confirmed_amount": str(einvoice_confirmed_amount),
            "non_electronic_invoice_confirmed_amount": str(non_einvoice_confirmed_amount),
            "electronic_invoice_pending_count": pending_payments.filter(subscription__requires_electronic_invoice=True).count(),
            "non_electronic_invoice_pending_count": pending_payments.filter(subscription__requires_electronic_invoice=False).count(),
        })


class SubscriptionAddonViewSet(viewsets.ModelViewSet):
    serializer_class = SubscriptionAddonSerializer
    permission_classes = [IsAuthenticated, IsSuperAdmin]
    queryset = SubscriptionAddon.objects.select_related("subscription", "subscription__tenant")
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        qs = super().get_queryset()
        parent = self.request.query_params.get("subscription")
        tenant = self.request.query_params.get("tenant")
        return qs.filter(**({"subscription_id": parent} if parent else {})).filter(**({"subscription__tenant_id": tenant} if tenant else {}))

    def perform_create(self, serializer):
        addon = serializer.save(name_snapshot=serializer.validated_data.pop("name", "") or serializer.validated_data.get("code", ""),
                                unit_price_snapshot=serializer.validated_data.pop("unit_price", 0), created_by=self.request.user)
        SubscriptionHistory.objects.create(subscription=addon.subscription, actor=self.request.user, action="addon_added",
            details={"addon": addon.code, "quantity": addon.quantity})

    @action(detail=True, methods=["post"])
    def deactivate(self, request, pk=None):
        addon = get_object_or_404(self.get_queryset().select_related("subscription"), pk=pk)
        if addon.is_active:
            addon.is_active = False
            addon.status = SubscriptionAddon.Status.CANCELED
            addon.save(update_fields=["is_active", "status"])
            SubscriptionHistory.objects.create(subscription=addon.subscription, actor=request.user,
                action="addon_deactivated", details={"addon": addon.code})
        return Response(self.get_serializer(addon).data)


class SubscriptionPaymentViewSet(viewsets.ModelViewSet):
    serializer_class = SubscriptionPaymentSerializer
    permission_classes = [IsAuthenticated, FinanceOrSuperAdmin]
    queryset = SubscriptionPayment.objects.select_related("subscription", "subscription__tenant", "subscription__plan")
    http_method_names = ["get", "post", "delete", "head", "options"]

    def destroy(self, request, *args, **kwargs):
        from apps.billing.models import SubscriptionModuleBalance
        from .services import confirmed_period_total, subscription_period_amount

        with transaction.atomic():
            payment = get_object_or_404(
                SubscriptionPayment.objects.select_for_update().select_related("subscription"),
                pk=kwargs["pk"],
            )
            sub = payment.subscription
            was_confirmed = payment.status == SubscriptionPayment.Status.CONFIRMED
            p_start, p_end = payment.period_start, payment.period_end
            evidence = payment.external_evidence if isinstance(payment.external_evidence, dict) else {}
            is_topup = evidence.get("kind") == "document_topup"
            topup_docs = int(evidence.get("documents_count") or 0) if is_topup else 0

            SubscriptionHistory.objects.create(
                subscription=sub,
                actor=request.user,
                action="payment_deleted",
                details={
                    "payment_id": payment.pk,
                    "amount": str(payment.amount),
                    "previous_status": payment.status,
                    "payment_method": payment.payment_method,
                    "payment_kind": payment.payment_kind,
                    "reference": payment.provider_reference,
                    "documents_reverted": topup_docs,
                },
            )
            payment.delete()

            balances = list(
                SubscriptionModuleBalance.objects.select_for_update().filter(
                    subscription=sub,
                    module=SubscriptionModuleBalance.Module.INVOICING,
                    status=SubscriptionModuleBalance.Status.ACTIVE,
                )
            )
            if is_topup and topup_docs > 0:
                sub.matias_assigned_documents = max(
                    int(sub.matias_consumed_documents or 0),
                    int(sub.matias_assigned_documents or 0) - topup_docs,
                )
                sub.rollover_documents = max(0, int(sub.rollover_documents or 0) - topup_docs)
                sub.save(update_fields=["matias_assigned_documents", "rollover_documents", "updated_at"])
                for bal in balances:
                    bal.quota = max(int(bal.consumed_documents or 0), int(bal.quota or 0) - topup_docs)
                    bal.save(update_fields=["quota", "updated_at"])
            elif was_confirmed and p_start == sub.current_period_start and p_end == sub.current_period_end:
                remaining_paid = confirmed_period_total(sub, p_start, p_end)
                required = subscription_period_amount(sub, p_start)
                if remaining_paid < required:
                    previous_status = sub.status
                    sub.status = Subscription.Status.PENDING if remaining_paid <= 0 else Subscription.Status.PAST_DUE
                    if remaining_paid <= 0:
                        sub.matias_assigned_documents = int(sub.matias_consumed_documents or 0)
                        sub.rollover_documents = 0
                        for bal in balances:
                            bal.quota = int(bal.consumed_documents or 0)
                            bal.save(update_fields=["quota", "updated_at"])
                        sub.save(update_fields=["status", "matias_assigned_documents", "rollover_documents", "updated_at"])
                    else:
                        sub.save(update_fields=["status", "updated_at"])
                    SubscriptionHistory.objects.create(
                        subscription=sub,
                        actor=request.user,
                        action="transition",
                        from_status=previous_status,
                        to_status=sub.status,
                        details={"reason": "Pago confirmado eliminado; cupo y saldo del período revertidos."},
                    )
        return Response(status=204)

    def get_queryset(self):
        qs = super().get_queryset()
        subscription = self.request.query_params.get("subscription")
        tenant = self.request.query_params.get("tenant")
        status_filter = self.request.query_params.get("status")
        payment_kind = self.request.query_params.get("payment_kind")
        search = self.request.query_params.get("search")
        if subscription:
            qs = qs.filter(subscription_id=subscription)
        if tenant:
            qs = qs.filter(subscription__tenant_id=tenant)
        if status_filter:
            qs = qs.filter(status=status_filter)
        if payment_kind:
            qs = qs.filter(payment_kind=payment_kind)
        if search:
            qs = qs.filter(
                Q(subscription__tenant__name__icontains=search)
                | Q(subscription__tenant__nit__icontains=search)
                | Q(provider_reference__icontains=search)
                | Q(payment_method__icontains=search)
            )
        return qs

    def perform_create(self, serializer):
        from decimal import Decimal
        subscription = serializer.validated_data["subscription"]
        kind = serializer.validated_data.get("payment_kind", "initial")
        amount = Decimal(str(serializer.validated_data["amount"])).quantize(Decimal("0.01"))
        start = end = None  # Allocation is assigned by the server, never selected by the browser.
        if kind == "renewal":
            start = start or subscription.planned_period_start
            end = end or subscription.planned_period_end
            if not start or not end:
                raise ValidationError("Planifica la renovación antes de registrar su pago.")
            from .services import resolve_renewal_base_price
            expected = resolve_renewal_base_price(subscription)
        else:
            start = start or subscription.current_period_start
            end = end or subscription.current_period_end
            expected = subscription.price_snapshot

        if kind in ("initial", "renewal") and expected is not None:
            expected_dec = Decimal(str(expected)).quantize(Decimal("0.01"))
            if amount != expected_dec:
                raise ValidationError(
                    {
                        "amount": f"El monto del pago ({amount}) debe coincidir exactamente con el valor de la suscripción ({expected_dec})."
                    }
                )

        plan_name = (
            (subscription.pending_plan_snapshot or {}).get("name")
            if kind == "renewal" and subscription.pending_plan_snapshot
            else (subscription.plan_snapshot or {}).get("name")
        ) or (subscription.plan.name if subscription.plan_id else "")
        payment = serializer.save(status=SubscriptionPayment.Status.PENDING, period_start=start,
                                  period_end=end, currency=subscription.currency,
                                  plan_name_snapshot=plan_name)
        SubscriptionHistory.objects.create(
            subscription=payment.subscription,
            actor=self.request.user,
            action="payment_created",
            details={
                "payment_id": payment.pk,
                "amount": str(payment.amount),
                "payment_kind": kind,
                "payment_method": payment.payment_method,
                "reference": payment.provider_reference,
                "concept": plan_name,
            },
        )

    @action(detail=True, methods=["post"], url_path="verify")
    def verify(self, request, pk=None):
        allowed = {"decision", "paid_at", "evidence_reference", "notes"}
        if set(request.data.keys()) - allowed:
            raise ValidationError("Campos no permitidos; el actor y la fecha de verificación los asigna el servidor.")
        payment = get_object_or_404(self.get_queryset(), pk=pk)
        paid_at = request.data.get("paid_at")
        if paid_at:
            from django.utils.dateparse import parse_datetime
            paid_at = parse_datetime(paid_at) if isinstance(paid_at, str) else paid_at
            if not paid_at:
                raise ValidationError({"paid_at": "Fecha ISO-8601 inválida."})
        try:
            payment = verify_manual_payment(payment_id=payment.pk,
                decision=request.data.get("decision"), paid_at=paid_at,
                evidence_reference=request.data.get("evidence_reference"),
                notes=request.data.get("notes"), actor=request.user)
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        return Response(self.get_serializer(payment).data)

    @action(detail=True, methods=["post"])
    def refund(self, request, pk=None):
        payment = get_object_or_404(self.get_queryset(), pk=pk)
        try:
            payment = set_payment_terminal_status(payment_id=payment.pk,
                status=SubscriptionPayment.Status.REFUNDED, actor=request.user,
                reason=request.data.get("reason", ""))
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        return Response(self.get_serializer(payment).data)
