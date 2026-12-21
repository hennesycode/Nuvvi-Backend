from django.contrib import admin

from .models import NuvviPayConfig, NuvviPayDevice, NuvviPayMovement, NuvviPayPairingCode


@admin.register(NuvviPayConfig)
class NuvviPayConfigAdmin(admin.ModelAdmin):
    list_display = ("company", "is_active", "capture_notifications", "capture_sms", "local_alerts_enabled", "updated_at")
    readonly_fields = (
        "shortcut_token_prefix",
        "shortcut_token_last4",
        "shortcut_token_hash",
        "shortcut_token_created_at",
        "shortcut_token_last_used_at",
    )


@admin.register(NuvviPayDevice)
class NuvviPayDeviceAdmin(admin.ModelAdmin):
    list_display = ("name", "company", "platform", "is_active", "last_seen_at", "created_at")
    search_fields = ("name", "device_uid", "company__legal_name", "company__nit")
    list_filter = ("platform", "is_active")


@admin.register(NuvviPayPairingCode)
class NuvviPayPairingCodeAdmin(admin.ModelAdmin):
    list_display = ("code", "company", "created_by", "expires_at", "used_at")
    search_fields = ("code", "company__legal_name")


@admin.register(NuvviPayMovement)
class NuvviPayMovementAdmin(admin.ModelAdmin):
    list_display = ("source", "kind", "amount_cop", "sender_name", "company", "received_at", "created_at")
    list_filter = ("source", "kind")
    search_fields = ("sender_name", "company__legal_name", "client_event_id")
    readonly_fields = ("idempotency_key",)
