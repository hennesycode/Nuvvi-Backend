from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path
from rest_framework.routers import DefaultRouter
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from apps.billing.views import BillingAlertViewSet, DigitalCertificateViewSet, DocumentConsumptionRuleViewSet, DocumentRechargePackageViewSet, DocumentUsageRecordViewSet, ProviderCapacityPoolViewSet, SubscriptionModuleBalanceViewSet
from apps.billing.wompi_views import WompiConfigView, WompiTestConnectionView, WompiToggleMethodView
from apps.billing.wompi_checkout import (
    PublicCheckoutChargeView,
    PublicCheckoutOrderCreateView,
    PublicCheckoutOrderStatusView,
    PublicWompiMethodsView,
    PublicWompiPseBanksView,
    WompiWebhookView,
)
from apps.invoicing.views_contingency import MatiasWebhookView

billing_router = DefaultRouter()
billing_router.register("billing/provider-capacity", ProviderCapacityPoolViewSet, basename="provider-capacity")
billing_router.register("billing/module-balances", SubscriptionModuleBalanceViewSet, basename="module-balance")
billing_router.register("billing/consumption-rules", DocumentConsumptionRuleViewSet, basename="consumption-rule")
billing_router.register("billing/document-usage", DocumentUsageRecordViewSet, basename="document-usage")
billing_router.register("billing/alerts", BillingAlertViewSet, basename="billing-alert")
billing_router.register("billing/certificates", DigitalCertificateViewSet, basename="digital-certificate")
billing_router.register("billing/recharge-packages", DocumentRechargePackageViewSet, basename="recharge-package")

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/", include("apps.core.urls")),
    path("api/", include("apps.accounts.urls")),
    path("api/", include("apps.tenants.urls")),
    path("api/", include("apps.plans.urls")),
    path("api/", include("apps.subscriptions.urls")),
    path("api/", include("apps.leads.urls")),
    path("api/", include("apps.audit.urls")),
    path("api/", include("apps.dian.urls")),
    path("api/", include("apps.companies.urls")),
    path("api/", include("apps.contacts.urls")),
    path("api/media/", include("apps.media.urls")),
    path("api/inventory/", include("apps.inventory.urls")),
    path("api/invoicing/", include("apps.invoicing.urls")),
    path("api/radian/", include("apps.radian.urls")),
    path("api/suppliers/", include("apps.suppliers.urls")),
    path("api/support-documents/", include("apps.support_documents.urls")),
    path("api/pos/", include("apps.pos.urls")),
    path("api/receivables/", include("apps.receivables.urls")),
    path("api/api-keys/", include("apps.api_keys.urls")),
    path("api/v1/nuvvipay/", include("apps.nuvvipay.v1_urls")),
    path("api/v1/", include("apps.api_keys.v1_urls")),
    path("api/nuvvipay/", include("apps.nuvvipay.urls")),
    path("api/webhooks/matias/", MatiasWebhookView.as_view(), name="matias-webhook"),
    path("api/webhooks/matias/<uuid:subscription_id>/", MatiasWebhookView.as_view(), name="matias-webhook-scoped"),
    path("api/billing/wompi-config/", WompiConfigView.as_view(), name="wompi-config"),
    path("api/billing/wompi-config/toggle-method/", WompiToggleMethodView.as_view(), name="wompi-toggle-method"),
    path("api/billing/wompi-config/test/", WompiTestConnectionView.as_view(), name="wompi-test"),
    path("api/public/checkout/wompi-methods/", PublicWompiMethodsView.as_view(), name="public-wompi-methods"),
    path("api/public/checkout/pse-banks/", PublicWompiPseBanksView.as_view(), name="public-wompi-pse-banks"),
    path("api/public/checkout/orders/", PublicCheckoutOrderCreateView.as_view(), name="public-checkout-orders"),
    path("api/public/checkout/orders/<str:reference>/charge/", PublicCheckoutChargeView.as_view(), name="public-checkout-charge"),
    path("api/public/checkout/orders/<str:reference>/status/", PublicCheckoutOrderStatusView.as_view(), name="public-checkout-status"),
    path("api/webhooks/wompi/", WompiWebhookView.as_view(), name="wompi-webhook"),
    path("api/", include(billing_router.urls)),
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path("api/docs/", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
