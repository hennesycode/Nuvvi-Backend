from django.urls import path

from . import views

urlpatterns = [
    path("app/login/", views.NuvviPayAppLoginView.as_view(), name="nuvvipay-app-login"),
    path("app/device/", views.NuvviPayAppDeviceRegisterView.as_view(), name="nuvvipay-app-device"),
    path("shortcuts/token/", views.NuvviPayShortcutTokenView.as_view(), name="nuvvipay-shortcut-token"),
    path("shortcuts/ingest/", views.NuvviPayShortcutIngestView.as_view(), name="nuvvipay-shortcuts-ingest"),
    path("app/pairing/claim/", views.NuvviPayAppPairingClaimView.as_view(), name="nuvvipay-app-pairing-claim"),
    path("context/", views.NuvviPayContextView.as_view(), name="nuvvipay-context"),
    path("config/", views.NuvviPayConfigView.as_view(), name="nuvvipay-config"),
    path("pairing/", views.NuvviPayPairingCreateView.as_view(), name="nuvvipay-pairing"),
    path("devices/", views.NuvviPayDeviceListView.as_view(), name="nuvvipay-devices"),
    path("devices/<uuid:device_id>/revoke/", views.NuvviPayDeviceRevokeView.as_view(), name="nuvvipay-device-revoke"),
    path("movements/", views.NuvviPayMovementListCreateView.as_view(), name="nuvvipay-movements"),
    path("movements/<uuid:movement_id>/voice/", views.NuvviPayMovementVoiceView.as_view(), name="nuvvipay-movement-voice"),
    path("voice/preview/", views.NuvviPayVoicePreviewView.as_view(), name="nuvvipay-voice-preview"),
    path("voice/options/", views.NuvviPayVoiceOptionsView.as_view(), name="nuvvipay-voice-options"),
]
