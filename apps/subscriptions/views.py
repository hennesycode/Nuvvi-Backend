from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import viewsets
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
from .services import (add_billing_period, set_payment_terminal_status, subscription_period_amount,
                       verify_manual_payment)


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
    filterset_fields = ("tenant", "plan", "bundle", "status", "billing_cycle")
    search_fields = ("tenant__name", "tenant__legal_name", "plan__name", "bundle__name")
    ordering_fields = ("created_at", "current_period_end", "price_snapshot")
    http_method_names = ["get", "post", "put", "patch", "head", "options"]

    def get_permissions(self):
        if self.action in ("list", "retrieve"):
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
        return qs

    def perform_create(self, serializer):
        with transaction.atomic():
            obj = serializer.save()
            SubscriptionHistory.objects.create(subscription=obj, actor=self.request.user, action="created",
                to_status=obj.status, details={"plan_snapshot": obj.plan_snapshot, "price": str(obj.price_snapshot)})

    def perform_update(self, serializer):
        with transaction.atomic():
            instance = serializer.save()
            SubscriptionHistory.objects.create(subscription=instance, actor=self.request.user, action="updated",
                from_status=instance.status, to_status=instance.status, details={"fields": sorted(serializer.validated_data.keys())})

    @action(detail=True, methods=["post"])
    def transition(self, request, pk=None):
        allowed = {
            Subscription.Status.PENDING: {Subscription.Status.INACTIVE, Subscription.Status.ARCHIVED},
            Subscription.Status.TRIALING: {Subscription.Status.CANCELED, Subscription.Status.EXPIRED},
            Subscription.Status.ACTIVE: {Subscription.Status.PAST_DUE, Subscription.Status.SUSPENDED, Subscription.Status.CANCELED, Subscription.Status.EXPIRED, Subscription.Status.ARCHIVED},
            Subscription.Status.PAST_DUE: {Subscription.Status.SUSPENDED, Subscription.Status.CANCELED, Subscription.Status.EXPIRED, Subscription.Status.INACTIVE, Subscription.Status.ARCHIVED},
            Subscription.Status.INACTIVE: {Subscription.Status.ARCHIVED},
            Subscription.Status.ARCHIVED: set(),
            Subscription.Status.SUSPENDED: {Subscription.Status.CANCELED, Subscription.Status.EXPIRED},
            Subscription.Status.CANCELED: set(),
            Subscription.Status.EXPIRED: {Subscription.Status.CANCELED, Subscription.Status.ARCHIVED},
        }
        target = request.data.get("status")
        if target not in Subscription.Status.values:
            raise ValidationError({"status": "Estado no reconocido."})
        with transaction.atomic():
            obj = get_object_or_404(self.get_queryset().select_for_update(), pk=pk)
            if target not in allowed[obj.status]:
                raise ValidationError({"status": f"Transición no permitida: {obj.status} → {target}."})
            previous = obj.status
            obj.status = target
            obj.save(update_fields=["status", "updated_at"])
            SubscriptionHistory.objects.create(subscription=obj, actor=request.user, action="transition",
                from_status=previous, to_status=target, details=request.data.get("reason", {}) if isinstance(request.data.get("reason", {}), dict) else {"reason": request.data["reason"]})
        return Response(self.get_serializer(obj).data)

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
            obj.save(update_fields=["billing_anchor_day", "planned_period_start", "planned_period_end", "updated_at"])
            SubscriptionHistory.objects.create(subscription=obj, actor=request.user, action="renewal_planned",
                from_status=obj.status, to_status=obj.status, details={"period_start": start.isoformat(), "period_end": end.isoformat(),
                    "amount_due": str(subscription_period_amount(obj))})
        return Response(self.get_serializer(obj).data)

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
            if next_cycle not in Subscription.BillingCycle.values:
                raise ValidationError({"billing_cycle": "Ciclo de facturación no reconocido."})
            obj.billing_cycle = next_cycle
            if bundle_id:
                bundle = PlanBundle.objects.select_related("billing_plan", "payroll_plan").get(pk=bundle_id)
                if not bundle.is_active:
                    raise ValidationError("El combo no está activo.")
                obj.bundle, obj.plan = bundle, bundle.billing_plan
            else:
                plan = Plan.objects.get(pk=plan_id)
                if not plan.is_active:
                    raise ValidationError("El plan no está activo.")
                obj.bundle, obj.plan = None, plan
            try:
                from decimal import Decimal, InvalidOperation
                if agreed_price is not None:
                    try:
                        agreed_price = Decimal(str(agreed_price))
                    except (InvalidOperation, TypeError, ValueError):
                        raise ValidationError({"agreed_price": "Indica un precio acordado válido."})
                    if agreed_price < 0:
                        raise ValidationError({"agreed_price": "El precio acordado no puede ser negativo."})
                obj.snapshot_current_plan(agreed_price=agreed_price)
            except DjangoValidationError as exc:
                raise ValidationError(str(exc)) from exc
            obj.save(update_fields=["plan", "bundle", "billing_cycle", "plan_snapshot", "permissions_snapshot", "limits_snapshot", "price_snapshot", "updated_at"])
            SubscriptionHistory.objects.create(subscription=obj, actor=request.user, action="plan_changed",
                from_status=obj.status, to_status=obj.status, details={"from": previous, "to": obj.plan_snapshot,
                    "previous_price": str(previous.get("price", "")), "price": str(obj.price_snapshot)})
        return Response(self.get_serializer(obj).data)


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
    queryset = SubscriptionPayment.objects.select_related("subscription", "subscription__tenant")
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        qs = super().get_queryset()
        subscription = self.request.query_params.get("subscription")
        tenant = self.request.query_params.get("tenant")
        if subscription:
            qs = qs.filter(subscription_id=subscription)
        if tenant:
            qs = qs.filter(subscription__tenant_id=tenant)
        return qs

    def perform_create(self, serializer):
        subscription = serializer.validated_data["subscription"]
        kind = serializer.validated_data.get("payment_kind", "initial")
        start = end = None  # Allocation is assigned by the server, never selected by the browser.
        if kind == "renewal":
            start = start or subscription.planned_period_start
            end = end or subscription.planned_period_end
            if not start or not end:
                raise ValidationError("Planifica la renovación antes de registrar su pago.")
        else:
            start = start or subscription.current_period_start
            end = end or subscription.current_period_end
        payment = serializer.save(status=SubscriptionPayment.Status.PENDING, period_start=start,
                                  period_end=end, currency=subscription.currency)
        SubscriptionHistory.objects.create(subscription=payment.subscription, actor=self.request.user,
            action="payment_created", details={"payment_id": payment.pk, "amount": str(payment.amount)})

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
