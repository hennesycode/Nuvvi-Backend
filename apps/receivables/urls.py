from django.urls import path

from .views import (
    ReceivableAccountDetailView,
    ReceivableAccountListView,
    ReceivableByInvoiceSyncView,
    ReceivableByInvoiceView,
    ReceivableFiltersView,
    ReceivablePaymentCreateView,
    ReceivablePaymentMeansView,
    ReceivablePaymentReceiptView,
    ReceivablePaymentReverseView,
    ReceivableSummaryView,
    ReceivableSyncIssuesRetryView,
    ReceivableSyncIssuesView,
)

urlpatterns = [
    path("summary/", ReceivableSummaryView.as_view(), name="receivables-summary"),
    path("filters/", ReceivableFiltersView.as_view(), name="receivables-filters"),
    path("payment-means/", ReceivablePaymentMeansView.as_view(), name="receivables-payment-means"),
    path("accounts/", ReceivableAccountListView.as_view(), name="receivables-accounts"),
    path("accounts/<uuid:account_id>/", ReceivableAccountDetailView.as_view(), name="receivables-account-detail"),
    path("accounts/<uuid:account_id>/payments/", ReceivablePaymentCreateView.as_view(), name="receivables-payment-create"),
    path("by-invoice/<uuid:invoice_id>/", ReceivableByInvoiceView.as_view(), name="receivables-by-invoice"),
    path("by-invoice/<uuid:invoice_id>/sync/", ReceivableByInvoiceSyncView.as_view(), name="receivables-by-invoice-sync"),
    path("payments/<uuid:payment_id>/reverse/", ReceivablePaymentReverseView.as_view(), name="receivables-payment-reverse"),
    path("payments/<uuid:payment_id>/receipt/", ReceivablePaymentReceiptView.as_view(), name="receivables-payment-receipt"),
    path("sync-issues/", ReceivableSyncIssuesView.as_view(), name="receivables-sync-issues"),
    path("sync-issues/retry/", ReceivableSyncIssuesRetryView.as_view(), name="receivables-sync-issues-retry"),
]
