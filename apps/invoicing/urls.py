from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import (
    AcquirerLookupView,
    InvoicePreparationView,
    InvoicePrepareView,
    InvoiceSummaryView,
    NumberingRangeView,
    SalesInvoiceViewSet,
)

router = DefaultRouter()
router.register("invoices", SalesInvoiceViewSet, basename="sales-invoice")

urlpatterns = [
    path("summary/", InvoiceSummaryView.as_view(), name="invoice-summary"),
    path("acquirer/", AcquirerLookupView.as_view(), name="acquirer-lookup"),
    path("numbering-ranges/", NumberingRangeView.as_view(), name="numbering-ranges"),
    path("invoices/<uuid:invoice_id>/prepare/", InvoicePrepareView.as_view(), name="invoice-prepare"),
    path("invoices/<uuid:invoice_id>/preparation/", InvoicePreparationView.as_view(), name="invoice-preparation"),
] + router.urls
