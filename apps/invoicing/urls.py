from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import AcquirerLookupView, InvoiceSummaryView, SalesInvoiceViewSet

router = DefaultRouter()
router.register("invoices", SalesInvoiceViewSet, basename="sales-invoice")

urlpatterns = [
    path("summary/", InvoiceSummaryView.as_view(), name="invoice-summary"),
    path("acquirer/", AcquirerLookupView.as_view(), name="acquirer-lookup"),
] + router.urls
