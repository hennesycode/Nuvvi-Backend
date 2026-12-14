from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import (
    AcquirerLookupView,
    EmissionConfigView,
    InvoiceEmissionView,
    InvoiceInventoryReconfirmView,
    InvoicePreparationView,
    InvoicePrepareView,
    InvoiceIssueView,
    InvoiceReconcileView,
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
    path("emission-config/", EmissionConfigView.as_view(), name="emission-config"),
    path("invoices/<uuid:invoice_id>/prepare/", InvoicePrepareView.as_view(), name="invoice-prepare"),
    path("invoices/<uuid:invoice_id>/preparation/", InvoicePreparationView.as_view(), name="invoice-preparation"),
    path("invoices/<uuid:invoice_id>/issue/", InvoiceIssueView.as_view(), name="invoice-issue"),
    path("invoices/<uuid:invoice_id>/emission/", InvoiceEmissionView.as_view(), name="invoice-emission"),
    path("invoices/<uuid:invoice_id>/reconcile/", InvoiceReconcileView.as_view(), name="invoice-reconcile"),
    path("invoices/<uuid:invoice_id>/reconfirm-inventory/", InvoiceInventoryReconfirmView.as_view(), name="invoice-reconfirm-inventory"),
] + router.urls
