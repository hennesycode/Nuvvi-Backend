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
from .views_sales import (
    PosCatalogSearchView,
    PosCheckoutView,
    PosFavoriteToggleView,
    PosPaymentMethodDetailView,
    PosPaymentMethodListCreateView,
    PosSaleCalculateView,
    PosSaleDetailView,
    PosSaleFiscalRecoverView,
    PosSaleHistoryView,
    PosSaleListCreateView,
    PosTerminalContextView,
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
    path("payment-methods/", PosPaymentMethodListCreateView.as_view(), name="pos-payment-methods"),
    path("payment-methods/<uuid:method_id>/", PosPaymentMethodDetailView.as_view(), name="pos-payment-method-detail"),
    path("terminal/context/", PosTerminalContextView.as_view(), name="pos-terminal-context"),
    path("catalog/", PosCatalogSearchView.as_view(), name="pos-catalog"),
    path("catalog/favorites/toggle/", PosFavoriteToggleView.as_view(), name="pos-favorite-toggle"),
    path("sales/calculate/", PosSaleCalculateView.as_view(), name="pos-sale-calculate"),
    path("sales/", PosSaleListCreateView.as_view(), name="pos-sales"),
    path("sales/history/", PosSaleHistoryView.as_view(), name="pos-sales-history"),
    path("sales/<uuid:sale_id>/", PosSaleDetailView.as_view(), name="pos-sale-detail"),
    path("sales/<uuid:sale_id>/fiscal-recover/", PosSaleFiscalRecoverView.as_view(), name="pos-sale-fiscal-recover"),
    path("checkout/", PosCheckoutView.as_view(), name="pos-checkout"),
]
