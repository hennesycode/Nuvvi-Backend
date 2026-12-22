from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class Subscription(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        ACTIVE = "active", "Active"
        PAST_DUE = "past_due", "Past Due"
        INACTIVE = "inactive", "Inactive"
        ARCHIVED = "archived", "Archived"
        # Legacy values retained while existing rows/clients are migrated.
        TRIALING = "trialing", "Legacy trialing"
        SUSPENDED = "suspended", "Legacy suspended"
        CANCELED = "canceled", "Legacy canceled"
        EXPIRED = "expired", "Legacy expired"

    class BillingCycle(models.TextChoices):
        MONTHLY = "monthly", "Monthly"
        QUARTERLY = "quarterly", "Quarterly"
        SEMIANNUAL = "semiannual", "Semiannual"
        YEARLY = "yearly", "Yearly"

    tenant = models.ForeignKey("tenants.Tenant", on_delete=models.CASCADE, related_name="subscriptions")
    # `plan` stays required for compatibility with the existing schema. A bundle
    # subscription uses its billing plan here and snapshots both components.
    plan = models.ForeignKey("plans.Plan", on_delete=models.PROTECT, related_name="subscriptions")
    bundle = models.ForeignKey("plans.PlanBundle", on_delete=models.PROTECT, null=True, blank=True, related_name="subscriptions")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    billing_cycle = models.CharField(max_length=10, choices=BillingCycle.choices, default=BillingCycle.MONTHLY)
    current_period_start = models.DateTimeField()
    current_period_end = models.DateTimeField()
    planned_period_start = models.DateTimeField(null=True, blank=True)
    planned_period_end = models.DateTimeField(null=True, blank=True)
    billing_anchor_day = models.PositiveSmallIntegerField(null=True, blank=True)
    plan_snapshot = models.JSONField(default=dict, blank=True)
    permissions_snapshot = models.JSONField(default=dict, blank=True)
    limits_snapshot = models.JSONField(default=dict, blank=True)
    price_snapshot = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    auto_renew = models.BooleanField(default=False)
    requires_electronic_invoice = models.BooleanField(
        default=True,
        help_text="Define si esta suscripción y sus cobros futuros generan factura electrónica DIAN.",
    )
    whatsapp_reminders_enabled = models.BooleanField(default=True)
    whatsapp_reminder_days = models.PositiveSmallIntegerField(default=5)
    rollover_documents = models.PositiveIntegerField(default=0)
    rollover_expires_at = models.DateTimeField(null=True, blank=True)
    matias_sync_status = models.CharField(max_length=20, default="not_synced")
    matias_quota_id = models.PositiveIntegerField(null=True, blank=True)
    matias_assigned_documents = models.PositiveIntegerField(default=0)
    matias_consumed_documents = models.PositiveIntegerField(default=0)
    matias_quota_start_date = models.DateField(null=True, blank=True)
    matias_quota_end_date = models.DateField(null=True, blank=True)
    matias_last_synced_at = models.DateTimeField(null=True, blank=True)
    matias_sync_error = models.TextField(blank=True, default="")
    pending_plan = models.ForeignKey("plans.Plan", on_delete=models.SET_NULL, null=True, blank=True, related_name="pending_subscriptions")
    pending_bundle = models.ForeignKey("plans.PlanBundle", on_delete=models.SET_NULL, null=True, blank=True, related_name="pending_subscriptions")
    pending_billing_cycle = models.CharField(max_length=10, blank=True, default="")
    pending_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    pending_plan_snapshot = models.JSONField(default=dict, blank=True)
    currency = models.CharField(max_length=3, default="COP")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "subscriptions_subscription"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.tenant.name} — {self.plan_snapshot.get('name', self.plan.name)}"

    @property
    def is_access_covered(self):
        from .services import subscription_access_covered
        return subscription_access_covered(self)

    def has_paid_access_at(self, at=None, company=None, module=None):
        """Return period-specific paid entitlement; billing should call this before consumption."""
        from .services import subscription_has_paid_access_at
        return subscription_has_paid_access_at(self, at=at, company=company, module=module)

    @property
    def effective_permissions(self):
        result = dict(self.permissions_snapshot or {})
        now = timezone.now()
        for addon in self.addons.filter(is_active=True, status=SubscriptionAddon.Status.ACTIVE).filter(
            models.Q(valid_from__isnull=True) | models.Q(valid_from__lte=now),
        ).filter(models.Q(valid_until__isnull=True) | models.Q(valid_until__gt=now)):
            result.update(addon.permissions or {})
        return result

    @property
    def effective_limits(self):
        result = dict(self.limits_snapshot or {})
        now = timezone.now()
        for addon in self.addons.filter(is_active=True, status=SubscriptionAddon.Status.ACTIVE).filter(
            models.Q(valid_from__isnull=True) | models.Q(valid_from__lte=now),
        ).filter(models.Q(valid_until__isnull=True) | models.Q(valid_until__gt=now)):
            for key, value in (addon.limits or {}).items():
                if isinstance(value, dict) and isinstance(result.get(key), dict):
                    merged = dict(result[key])
                    for nested_key, nested_value in value.items():
                        if isinstance(nested_value, (int, float)) and isinstance(merged.get(nested_key, 0), (int, float)):
                            merged[nested_key] = merged.get(nested_key, 0) + nested_value
                        else:
                            merged[nested_key] = nested_value
                    result[key] = merged
                    continue
                if isinstance(value, (int, float)) and isinstance(result.get(key, 0), (int, float)):
                    result[key] = result.get(key, 0) + value
                else:
                    result[key] = value
        return result

    def snapshot_current_plan(self, agreed_price=None, discount_percent=None):
        """Capture catalog terms once; later catalog edits do not rewrite the contract."""
        plan = self.plan
        bundle = self.bundle
        plans = [plan]
        if bundle:
            plans = [bundle.billing_plan, bundle.payroll_plan]
        self.plan_snapshot = {
            "name": bundle.name if bundle else plan.name,
            "kind": "bundle" if bundle else "plan",
            "plan_ids": [p.pk for p in plans],
            "billing_cycle": self.billing_cycle,
            "bundle_discount_percent": bundle.discount_percent if bundle else None,
            "bundle_features": bundle.features if bundle else None,
            "price": "pending",
            "currency": self.currency,
            "components": [
                {"id": p.pk, "code": p.code, "name": p.name, "version": p.version_number,
                 "short_description": p.short_description, "description": p.description,
                 "features": p.features, "plan_type": p.plan_type, "requires_base_plan": p.requires_base_plan,
                 "support_level": p.support_level, "quote_only": p.quote_only,
                 "price_monthly": str(p.monthly_price) if p.monthly_price is not None else None,
                 "price_yearly": str(p.yearly_price) if p.yearly_price is not None else None}
                for p in plans
            ],
        }
        self.permissions_snapshot = {}
        self.limits_snapshot = {}
        is_nuvvipay_only = bool(not bundle and plan.plan_type == plan.PlanType.NUVVIPAY)
        for p in plans:
            plan_permissions = {
                "inventory": p.has_inventory, "cash_register": p.has_cash_register,
                "api_access": p.has_api_access,
                "voice_alerts": p.has_voice_alerts,
                "ios_shortcuts": p.has_ios_shortcuts,
                "nuvvipay_only": is_nuvvipay_only,
                **{f"capability:{pc.capability.code}": pc.included_in_proposal
                   for pc in p.plan_capabilities.select_related("capability").all()},
            }
            for key, value in plan_permissions.items():
                self.permissions_snapshot[key] = bool(self.permissions_snapshot.get(key, False) or value)
            if p.plan_type == p.PlanType.PAYROLL_ADDON:
                module = "payroll"
            elif p.plan_type == p.PlanType.NUVVIPAY:
                module = "nuvvipay"
            else:
                module = "invoicing"
            module_limits = self.limits_snapshot.setdefault(module, {})
            for key in ("max_users", "accountant_users", "max_issuers", "max_branches",
                        "max_documents_per_month", "max_employees", "annual_document_quota",
                        "max_devices", "max_notifications_per_month"):
                value = getattr(p, key)
                if value is not None:
                    module_limits[key] = module_limits.get(key, 0) + value
        monthly = bundle.monthly_price if bundle else plan.monthly_price
        yearly = bundle.yearly_price if bundle else plan.yearly_price
        multiplier = {self.BillingCycle.MONTHLY: 1, self.BillingCycle.QUARTERLY: 3,
                      self.BillingCycle.SEMIANNUAL: 6, self.BillingCycle.YEARLY: 12}[self.billing_cycle]
        if agreed_price is not None:
            self.price_snapshot = agreed_price
            price_source = "agreed_price"
            formula = "manual agreed price; no catalog discount applied"
        elif self.billing_cycle == self.BillingCycle.YEARLY and yearly is not None:
            base_price = yearly
            price_source = "catalog_yearly_price"
            formula = "yearly_price"
        elif monthly is not None:
            base_price = monthly * multiplier
            price_source = "catalog_monthly_price"
            formula = f"monthly_price * {multiplier}"
        else:
            base_price = None

        if agreed_price is None:
            if base_price is None:
                self.price_snapshot = None
            else:
                from decimal import ROUND_HALF_UP
                disc = Decimal(str(discount_percent if discount_percent is not None else self.discount_percent or "0"))
                if disc > 0:
                    self.price_snapshot = (base_price * (Decimal("100") - disc) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    price_source = "catalog_discounted"
                    formula = f"{formula} * (100 - {disc}%)"
                else:
                    self.price_snapshot = base_price
        if self.price_snapshot is None:
            raise ValidationError("No hay precio catálogo; se requiere agreed_price.")
        self.plan_snapshot["price"] = str(self.price_snapshot)
        self.plan_snapshot["discount_percent"] = str(discount_percent if discount_percent is not None else self.discount_percent or "0.00")
        self.plan_snapshot["frequency"] = self.billing_cycle
        self.plan_snapshot["price_source"] = price_source
        self.plan_snapshot["price_formula"] = formula
        self.plan_snapshot["currency"] = self.currency
        self.plan_snapshot["catalog_discount_percent"] = bundle.discount_percent if bundle and price_source != "agreed_price" else None
        self.plan_snapshot["addon_costs"] = [
            {"code": addon.code, "name": addon.name_snapshot, "quantity": addon.quantity,
             "unit_price": str(addon.unit_price_snapshot), "billing_cycle": addon.billing_cycle,
             "total": str(addon.total_price)} for addon in self.addons.all()
        ] if self.pk else []


class SubscriptionAddon(models.Model):
    class BillingCycle(models.TextChoices):
        MONTHLY = "monthly", "Monthly"
        QUARTERLY = "quarterly", "Quarterly"
        SEMIANNUAL = "semiannual", "Semiannual"
        YEARLY = "yearly", "Yearly"
        ONE_TIME = "one_time", "One time"
    class Status(models.TextChoices):
        ACTIVE = "active", "Activo"
        SUSPENDED = "suspended", "Suspendido"
        EXPIRED = "expired", "Vencido"
        CANCELED = "canceled", "Cancelado"

    subscription = models.ForeignKey(Subscription, on_delete=models.CASCADE, related_name="addons")
    code = models.SlugField(max_length=80)
    name_snapshot = models.CharField(max_length=160)
    quantity = models.PositiveIntegerField(default=1)
    unit_price_snapshot = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    billing_cycle = models.CharField(max_length=12, choices=BillingCycle.choices, default=BillingCycle.MONTHLY)
    permissions = models.JSONField(default=dict, blank=True)
    limits = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.ACTIVE)
    valid_from = models.DateTimeField(null=True, blank=True)
    valid_until = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["code", "id"]

    @property
    def total_price(self):
        return self.unit_price_snapshot * self.quantity

    def clean(self):
        if self.valid_from and self.valid_until and self.valid_until <= self.valid_from:
            raise ValidationError({"valid_until": "La vigencia final debe ser posterior a la inicial."})


class SubscriptionPayment(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        CONFIRMED = "confirmed", "Confirmed"
        FAILED = "failed", "Failed"
        REFUNDED = "refunded", "Refunded"

    subscription = models.ForeignKey(Subscription, on_delete=models.PROTECT, related_name="payments")
    period_start = models.DateTimeField(null=True, blank=True)
    period_end = models.DateTimeField(null=True, blank=True)
    payment_kind = models.CharField(max_length=12, choices=[("initial", "Initial"), ("renewal", "Renewal"), ("partial", "Partial")], default="initial")
    plan_name_snapshot = models.CharField(max_length=255, blank=True, default="")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3, default="COP")
    payment_method = models.CharField(max_length=40, blank=True, default="manual")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    provider = models.CharField(max_length=80, blank=True, default="")
    provider_reference = models.CharField(max_length=160, blank=True, default="")
    external_evidence = models.JSONField(default=dict, blank=True)
    externally_verified_at = models.DateTimeField(null=True, blank=True)
    verified_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="verified_subscription_payments")
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def clean(self):
        if self.amount <= 0:
            raise ValidationError({"amount": "El pago debe ser mayor que cero."})
        if (self.period_start is None) != (self.period_end is None):
            raise ValidationError("Indica inicio y fin del período del pago.")
        if self.period_start and self.period_end <= self.period_start:
            raise ValidationError({"period_end": "El fin del período debe ser posterior al inicio."})
        if self.status == self.Status.CONFIRMED and not (
            self.externally_verified_at and self.provider_reference and self.external_evidence
        ):
            raise ValidationError("Un pago requiere referencia y evidencia verificable externa.")

    def save(self, *args, **kwargs):
        if self.status == self.Status.CONFIRMED:
            self.clean()
        return super().save(*args, **kwargs)


class SubscriptionHistory(models.Model):
    subscription = models.ForeignKey(Subscription, on_delete=models.CASCADE, related_name="history")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    action = models.CharField(max_length=40)
    from_status = models.CharField(max_length=20, blank=True, default="")
    to_status = models.CharField(max_length=20, blank=True, default="")
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["-created_at", "-pk"]
