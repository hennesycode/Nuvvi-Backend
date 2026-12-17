from django.contrib import admin
from .models import ApiKey, WebhookDelivery, WebhookEndpoint


@admin.register(ApiKey)
class ApiKeyAdmin(admin.ModelAdmin):
    list_display = ("name", "tenant", "company", "public_key", "key_prefix", "status", "is_active", "created_at", "last_used_at")
    list_filter = ("status", "is_active")
    search_fields = ("name", "tenant__name", "public_key", "key_prefix")
    ordering = ("-created_at",)
    readonly_fields = ("public_key", "key_prefix", "secret_last4", "hashed_key", "created_at", "updated_at", "regenerated_at", "revoked_at", "last_used_at")


@admin.register(WebhookEndpoint)
class WebhookEndpointAdmin(admin.ModelAdmin):
    list_display = ("name", "company", "url", "status", "is_active", "last_status_code", "last_delivered_at")
    list_filter = ("status", "is_active")
    search_fields = ("name", "url", "tenant__name")
    readonly_fields = ("secret_prefix", "secret_last4", "encrypted_signing_secret", "created_at", "updated_at", "regenerated_at", "revoked_at")


@admin.register(WebhookDelivery)
class WebhookDeliveryAdmin(admin.ModelAdmin):
    list_display = ("endpoint", "event_type", "status", "http_status", "latency_ms", "created_at")
    list_filter = ("status", "event_type")
    readonly_fields = ("endpoint", "event_id", "event_type", "payload", "status", "http_status", "latency_ms", "response_excerpt", "created_at")
