from django.urls import path

from .v1_views import (
    NuvviPayV1DevicesView,
    NuvviPayV1EventsView,
    NuvviPayV1MovementsView,
    NuvviPayV1StatusView,
)

urlpatterns = [
    path("events/", NuvviPayV1EventsView.as_view(), name="nuvvipay-v1-events"),
    path("movements/", NuvviPayV1MovementsView.as_view(), name="nuvvipay-v1-movements"),
    path("devices/", NuvviPayV1DevicesView.as_view(), name="nuvvipay-v1-devices"),
    path("status/", NuvviPayV1StatusView.as_view(), name="nuvvipay-v1-status"),
]
