from django.core.exceptions import ValidationError as DjangoValidationError
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.plans.models import Plan, PlanBundle
from apps.tenants.models import Tenant
from .models import Subscription, SubscriptionAddon, SubscriptionHistory, SubscriptionPayment


class SubscriptionAddonSerializer(serializers.ModelSerializer):
    total_price = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    name = serializers.CharField(write_only=True, required=False)
    unit_price = serializers.DecimalField(max_digits=12, decimal_places=2, write_only=True, required=False)

    def validate(self, attrs):
        starts = attrs.get("valid_from")
        ends = attrs.get("valid_until")
        if starts and ends and ends <= starts:
            raise serializers.ValidationError({"valid_until": "La vigencia final debe ser posterior a la inicial."})
        if attrs.get("unit_price", 0) < 0:
            raise serializers.ValidationError({"unit_price": "El precio no puede ser negativo."})
        return attrs

    class Meta:
        model = SubscriptionAddon
        fields = "__all__"
        read_only_fields = ("id", "created_at", "name_snapshot", "unit_price_snapshot", "is_active", "status", "created_by")

class SubscriptionPaymentSerializer(serializers.ModelSerializer):
    subscription_detail = serializers.SerializerMethodField()

    class Meta:
        model = SubscriptionPayment
        fields = "__all__"
        read_only_fields = ("id", "created_at", "status", "externally_verified_at", "verified_by", "paid_at", "external_evidence")

    def get_subscription_detail(self, obj) -> dict:
        sub = obj.subscription
        return {
            "id": sub.pk,
            "status": sub.status,
            "tenant_id": sub.tenant_id,
            "tenant_name": sub.tenant.name if sub.tenant_id else "",
            "tenant_nit": sub.tenant.nit if sub.tenant_id else "",
            "tenant_phone": sub.tenant.phone if sub.tenant_id else "",
            "plan_name": obj.plan_name_snapshot or (sub.plan_snapshot or {}).get("name") or (sub.plan.name if sub.plan_id else ""),
            "billing_cycle": sub.billing_cycle,
            "requires_electronic_invoice": bool(sub.requires_electronic_invoice),
        }

    def validate(self, attrs):
        if self.instance and self.instance.status == SubscriptionPayment.Status.CONFIRMED:
            raise serializers.ValidationError("Los pagos confirmados son inmutables.")
        if attrs.get("amount", 0) <= 0:
            raise serializers.ValidationError({"amount": "El pago debe ser mayor que cero."})
        return attrs


class SubscriptionHistorySerializer(serializers.ModelSerializer):
    class Meta:
        model = SubscriptionHistory
        fields = "__all__"


class SubscriptionSerializer(serializers.ModelSerializer):
    plan = serializers.PrimaryKeyRelatedField(queryset=Plan.objects.all(), required=False)
    bundle = serializers.PrimaryKeyRelatedField(queryset=PlanBundle.objects.all(), required=False, allow_null=True)
    tenant = serializers.PrimaryKeyRelatedField(queryset=Tenant.objects.all())
    tenant_detail = serializers.SerializerMethodField()
    addons = SubscriptionAddonSerializer(many=True, read_only=True)
    payments = SubscriptionPaymentSerializer(many=True, read_only=True)
    permissions = serializers.SerializerMethodField()
    effective_limits = serializers.SerializerMethodField()
    usage = serializers.SerializerMethodField()
    pricing_breakdown = serializers.SerializerMethodField()
    matias_quota = serializers.SerializerMethodField()
    certificate_summary = serializers.SerializerMethodField()
    pending_plan_change = serializers.SerializerMethodField()
    history = SubscriptionHistorySerializer(many=True, read_only=True)
    agreed_price = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, write_only=True)
    planned_start = serializers.DateTimeField(required=False, write_only=True)
    planned_end = serializers.DateTimeField(required=False, write_only=True)

    class Meta:
        model = Subscription
        fields = ("id", "tenant", "tenant_detail", "plan", "bundle",
                  "plan_snapshot", "status", "billing_cycle", "billing_anchor_day",
                  "current_period_start", "current_period_end", "planned_period_start", "planned_period_end",
                  "price_snapshot", "discount_percent", "auto_renew", "requires_electronic_invoice",
                  "whatsapp_reminders_enabled", "whatsapp_reminder_days",
                  "matias_quota", "certificate_summary", "pending_plan_change",
                  "currency", "addons", "payments", "permissions", "effective_limits",
                  "pricing_breakdown", "usage", "history", "agreed_price", "planned_start", "planned_end",
                  "created_at", "updated_at")
        read_only_fields = ("id", "plan_snapshot", "permissions_snapshot", "limits_snapshot", "price_snapshot",
                            "current_period_start", "current_period_end",
                            "planned_period_start", "planned_period_end", "billing_anchor_day",
                            "rollover_documents", "rollover_expires_at",
                            "matias_sync_status", "matias_quota_id", "matias_assigned_documents",
                            "matias_consumed_documents", "matias_quota_start_date", "matias_quota_end_date",
                            "matias_last_synced_at", "matias_sync_error",
                            "pending_plan", "pending_bundle", "pending_billing_cycle", "pending_price", "pending_plan_snapshot",
                            "created_at", "updated_at", "status")

    def get_tenant_detail(self, obj) -> dict:
        return {
            "id": obj.tenant_id,
            "name": obj.tenant.name,
            "nit": obj.tenant.nit,
            "email": obj.tenant.email,
            "phone": obj.tenant.phone,
        }

    def get_permissions(self, obj) -> dict:
        return obj.effective_permissions

    def get_effective_limits(self, obj) -> dict:
        return obj.effective_limits

    def get_pricing_breakdown(self, obj) -> dict:
        from .services import subscription_period_amount
        addons = []
        for addon in obj.addons.all():
            addons.append({"code": addon.code, "name": addon.name_snapshot, "quantity": addon.quantity,
                           "unit_price": str(addon.unit_price_snapshot), "billing_cycle": addon.billing_cycle,
                           "total": str(addon.total_price), "currency": obj.currency})
        return {"base_price": str(obj.price_snapshot), "frequency": obj.billing_cycle,
                "price_source": (obj.plan_snapshot or {}).get("price_source"),
                "price_formula": (obj.plan_snapshot or {}).get("price_formula"),
                "catalog_discount_percent": (obj.plan_snapshot or {}).get("catalog_discount_percent"),
                "addons": addons, "amount_due": str(subscription_period_amount(obj)), "currency": obj.currency}

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_certificate_summary(self, obj):
        from apps.billing.models import SubscriptionCertificateCharge
        from .services import add_billing_period

        charge = (
            SubscriptionCertificateCharge.objects.filter(
                tenant_id=obj.tenant_id,
                status=SubscriptionCertificateCharge.Status.PAID,
            )
            .order_by("-period_start", "-created_at")
            .first()
        )
        if charge is not None:
            valid_until = add_billing_period(charge.period_start, "yearly", anchor_day=charge.period_start.day)
            return {
                "status": charge.status,
                "amount_cop": int(charge.amount_cop),
                "billing_cycle": charge.billing_cycle,
                "period_start": charge.period_start.isoformat(),
                "valid_until": valid_until.isoformat(),
                "included_with_annual": False,
            }
        plan_obj = obj.bundle.billing_plan if obj.bundle_id else obj.plan
        if obj.billing_cycle == Subscription.BillingCycle.YEARLY and plan_obj and plan_obj.certificate_included_annual:
            valid_until = add_billing_period(obj.current_period_start, "yearly", anchor_day=obj.current_period_start.day)
            return {
                "status": "included",
                "amount_cop": 0,
                "billing_cycle": "yearly",
                "period_start": obj.current_period_start.isoformat(),
                "valid_until": valid_until.isoformat(),
                "included_with_annual": True,
            }
        return None

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_pending_plan_change(self, obj):
        if not obj.pending_plan_id and not obj.pending_bundle_id:
            return None
        return {
            "plan": obj.pending_plan_id,
            "bundle": obj.pending_bundle_id,
            "billing_cycle": obj.pending_billing_cycle or obj.billing_cycle,
            "price": str(obj.pending_price) if obj.pending_price is not None else None,
            "plan_name": (obj.pending_plan_snapshot or {}).get("name") or (obj.pending_bundle.name if obj.pending_bundle_id else obj.pending_plan.name),
        }

    def get_matias_quota(self, obj) -> dict:
        from django.db.models import Max
        from .matias_quota_service import compute_base_quota, get_subscription_consumption_breakdown
        from apps.billing.models import SubscriptionModuleBalance

        assigned = int(obj.matias_assigned_documents or 0)
        consumed = int(obj.matias_consumed_documents or 0)
        committed = int(
            SubscriptionModuleBalance.objects.filter(subscription=obj).aggregate(
                total=Max("committed_documents")
            )["total"]
            or 0
        )
        available = max(0, assigned - consumed - committed)
        percent = round((consumed / assigned) * 100, 1) if assigned > 0 else 0.0
        is_detail = bool(
            self.context.get("view") and getattr(self.context["view"], "action", None) == "retrieve"
        )
        return {
            "sync_status": obj.matias_sync_status,
            "quota_id": obj.matias_quota_id,
            "base_quota": compute_base_quota(obj),
            "rollover_documents": int(obj.rollover_documents or 0),
            "rollover_expires_at": obj.rollover_expires_at.isoformat() if obj.rollover_expires_at else None,
            "assigned_documents": assigned,
            "consumed_documents": consumed,
            "committed_documents": committed,
            "available_documents": available,
            "consumption_percent": percent,
            "start_date": obj.matias_quota_start_date.isoformat() if obj.matias_quota_start_date else None,
            "end_date": obj.matias_quota_end_date.isoformat() if obj.matias_quota_end_date else None,
            "last_synced_at": obj.matias_last_synced_at.isoformat() if obj.matias_last_synced_at else None,
            "sync_error": obj.matias_sync_error,
            "breakdown": get_subscription_consumption_breakdown(obj) if is_detail else None,
        }

    @extend_schema_field(serializers.ListField(child=serializers.DictField()))
    def get_usage(self, obj):
        try:
            from apps.billing.models import SubscriptionModuleBalance
            return list(SubscriptionModuleBalance.objects.filter(subscription=obj).values(
                "module", "quota", "committed_documents", "consumed_documents", "period_starts_at", "period_ends_at",
                "company_id", "company_nit_snapshot", "company__legal_name", "company__nit"))
        except (ImportError, RuntimeError):
            return []

    def validate(self, attrs):
        if self.instance and "tenant" in attrs and attrs["tenant"].pk != self.instance.tenant_id:
            raise serializers.ValidationError({"tenant": "Tenant es la cuenta comercial y no puede reasignarse."})
        bundle = attrs.get("bundle", getattr(self.instance, "bundle", None))
        plan = attrs.get("plan", getattr(self.instance, "plan", None))
        if not bundle and not plan:
            raise serializers.ValidationError({"plan": "Indica plan o combo comercial."})
        if bundle and plan and bundle.billing_plan_id != plan.pk:
            raise serializers.ValidationError({"plan": "Para un combo, plan debe ser el componente de facturación del combo."})
        if bundle and not bundle.is_active:
            raise serializers.ValidationError({"bundle": "El combo no está activo."})
        if plan and not plan.is_active:
            raise serializers.ValidationError({"plan": "El plan no está activo."})
        if attrs.get("agreed_price", 0) < 0:
            raise serializers.ValidationError({"agreed_price": "El precio acordado no puede ser negativo."})
        discount = attrs.get("discount_percent")
        if discount is not None and (discount < 0 or discount > 100):
            raise serializers.ValidationError({"discount_percent": "El descuento debe estar entre 0 y 100%."})
        if not self.instance and attrs.get("planned_start") and attrs.get("planned_end"):
            if attrs["planned_end"] <= attrs["planned_start"]:
                raise serializers.ValidationError({"planned_end": "La fecha de vencimiento debe ser posterior a la de inicio."})
        if self.instance:
            if "planned_start" in attrs:
                raise serializers.ValidationError({"planned_start": "La fecha planificada no se cambia en una suscripción existente."})
            if "agreed_price" in attrs:
                raise serializers.ValidationError({"agreed_price": "Usa change-plan para registrar condiciones de precio nuevas."})
            immutable = {"current_period_start", "current_period_end", "billing_cycle"}.intersection(attrs)
            if immutable:
                raise serializers.ValidationError({field: "Usa una acción de dominio; no se puede editar el período directamente." for field in immutable})
        return attrs

    def create(self, validated_data):
        from .services import add_billing_period

        agreed_price = validated_data.pop("agreed_price", None)
        planned_start = validated_data.pop("planned_start", None)
        planned_end = validated_data.pop("planned_end", None)
        if planned_start is None:
            raise serializers.ValidationError({"planned_start": "Indica la fecha de inicio planificada."})
        bundle = validated_data.get("bundle")
        if bundle and not validated_data.get("plan"):
            validated_data["plan"] = bundle.billing_plan
        cycle = validated_data.get("billing_cycle", Subscription.BillingCycle.MONTHLY)
        anchor_day = planned_start.day
        if planned_end is None:
            planned_end = add_billing_period(planned_start, cycle, anchor_day)
        validated_data.update({
            "status": Subscription.Status.PENDING,
            "current_period_start": planned_start,
            "current_period_end": planned_end,
            "planned_period_start": planned_start,
            "planned_period_end": planned_end,
            "billing_anchor_day": anchor_day,
        })
        obj = Subscription(**validated_data)
        try:
            obj.snapshot_current_plan(agreed_price=agreed_price, discount_percent=validated_data.get("discount_percent"))
        except DjangoValidationError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        obj.save()
        return obj

    def update(self, instance, validated_data):
        if any(field in validated_data for field in ("plan", "bundle")):
            raise serializers.ValidationError("Usa la acción change-plan para preservar historial y snapshots.")
        if "status" in self.initial_data:
            raise serializers.ValidationError({"status": "Usa la acción transition."})
        return super().update(instance, validated_data)
