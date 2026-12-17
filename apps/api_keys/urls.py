from django.urls import path

from .views import (
    ApiKeyDetailView,
    ApiKeyListCreateView,
    ApiKeyRegenerateView,
    ApiKeyRevokeView,
    ApiKeyToggleView,
    WebhookEndpointDeliveriesView,
    WebhookEndpointDetailView,
    WebhookEndpointListCreateView,
    WebhookEndpointRegenerateView,
    WebhookEndpointRevokeView,
    WebhookEndpointTestView,
    WebhookEndpointToggleView,
)

urlpatterns = [
    path("", ApiKeyListCreateView.as_view(), name="api-key-list-create"),
    path("<int:key_id>/", ApiKeyDetailView.as_view(), name="api-key-detail"),
    path("<int:key_id>/toggle/", ApiKeyToggleView.as_view(), name="api-key-toggle"),
    path("<int:key_id>/revoke/", ApiKeyRevokeView.as_view(), name="api-key-revoke"),
    path("<int:key_id>/regenerate/", ApiKeyRegenerateView.as_view(), name="api-key-regenerate"),
    path("webhooks/", WebhookEndpointListCreateView.as_view(), name="webhook-list-create"),
    path("webhooks/<int:webhook_id>/", WebhookEndpointDetailView.as_view(), name="webhook-detail"),
    path("webhooks/<int:webhook_id>/toggle/", WebhookEndpointToggleView.as_view(), name="webhook-toggle"),
    path("webhooks/<int:webhook_id>/revoke/", WebhookEndpointRevokeView.as_view(), name="webhook-revoke"),
    path("webhooks/<int:webhook_id>/regenerate/", WebhookEndpointRegenerateView.as_view(), name="webhook-regenerate"),
    path("webhooks/<int:webhook_id>/test/", WebhookEndpointTestView.as_view(), name="webhook-test"),
    path("webhooks/<int:webhook_id>/deliveries/", WebhookEndpointDeliveriesView.as_view(), name="webhook-deliveries"),
]
