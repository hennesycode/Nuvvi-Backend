from django.contrib import admin

from .models import Subscription, SubscriptionAddon, SubscriptionHistory, SubscriptionPayment


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = ("tenant", "plan", "bundle", "status", "billing_cycle", "requires_electronic_invoice", "price_snapshot", "current_period_end")
    list_filter = ("status", "billing_cycle", "requires_electronic_invoice", "plan", "bundle")
    search_fields = ("tenant__name", "tenant__legal_name", "plan__name", "bundle__name")
    ordering = ("-created_at",)
    readonly_fields = ("plan_snapshot", "permissions_snapshot", "limits_snapshot", "price_snapshot", "created_at", "updated_at")
    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False


@admin.register(SubscriptionAddon)
class SubscriptionAddonAdmin(admin.ModelAdmin):
    list_display = ("subscription", "code", "quantity", "unit_price_snapshot", "is_active")
    readonly_fields = tuple(field.name for field in SubscriptionAddon._meta.fields)
    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False


@admin.register(SubscriptionPayment)
class SubscriptionPaymentAdmin(admin.ModelAdmin):
    list_display = ("subscription", "amount", "currency", "status", "provider", "provider_reference", "externally_verified_at")
    list_filter = ("status", "provider", "currency")
    search_fields = ("subscription__tenant__name", "provider_reference")
    readonly_fields = tuple(field.name for field in SubscriptionPayment._meta.fields)
    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False


@admin.register(SubscriptionHistory)
class SubscriptionHistoryAdmin(admin.ModelAdmin):
    list_display = ("subscription", "action", "from_status", "to_status", "actor", "created_at")
    list_filter = ("action", "from_status", "to_status")
    search_fields = ("subscription__tenant__name", "actor__email")
    readonly_fields = tuple(field.name for field in SubscriptionHistory._meta.fields)
    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False
