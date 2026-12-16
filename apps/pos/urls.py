from django.urls import path

from .views import (
    PosConfigView,
    PosEstablishmentDetailView,
    PosEstablishmentListCreateView,
    PosRegisterDetailView,
    PosRegisterListCreateView,
    PosShiftCashMovementView,
    PosShiftCloseView,
    PosShiftListView,
    PosShiftOpenView,
)

urlpatterns = [
    path("config/", PosConfigView.as_view(), name="pos-config"),
    path("establishments/", PosEstablishmentListCreateView.as_view(), name="pos-establishments"),
    path("establishments/<uuid:establishment_id>/", PosEstablishmentDetailView.as_view(), name="pos-establishment-detail"),
    path("registers/", PosRegisterListCreateView.as_view(), name="pos-registers"),
    path("registers/<uuid:register_id>/", PosRegisterDetailView.as_view(), name="pos-register-detail"),
    path("shifts/", PosShiftListView.as_view(), name="pos-shifts"),
    path("shifts/open/", PosShiftOpenView.as_view(), name="pos-shift-open"),
    path("shifts/<uuid:shift_id>/close/", PosShiftCloseView.as_view(), name="pos-shift-close"),
    path("shifts/<uuid:shift_id>/cash-movements/", PosShiftCashMovementView.as_view(), name="pos-shift-cash-movement"),
]
