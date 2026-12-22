from django.urls import path

from .v1_views import (
    NuvviPayV1DevicesView,
    NuvviPayV1EventsView,
    NuvviPayV1MovementsView,
    NuvviPayV1MovementVoiceView,
    NuvviPayV1StatusView,
    NuvviPayV1VoiceOptionsView,
    NuvviPayV1VoicePreviewView,
)

urlpatterns = [
    path("events/", NuvviPayV1EventsView.as_view(), name="nuvvipay-v1-events"),
    path("movements/", NuvviPayV1MovementsView.as_view(), name="nuvvipay-v1-movements"),
    path("movements/<uuid:movement_id>/voice/", NuvviPayV1MovementVoiceView.as_view(), name="nuvvipay-v1-movement-voice"),
    path("voice/options/", NuvviPayV1VoiceOptionsView.as_view(), name="nuvvipay-v1-voice-options"),
    path("voice/preview/", NuvviPayV1VoicePreviewView.as_view(), name="nuvvipay-v1-voice-preview"),
    path("devices/", NuvviPayV1DevicesView.as_view(), name="nuvvipay-v1-devices"),
    path("status/", NuvviPayV1StatusView.as_view(), name="nuvvipay-v1-status"),
]
