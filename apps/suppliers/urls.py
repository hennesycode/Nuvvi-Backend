from django.urls import path

from .views import (
    SupplierDetailView,
    SupplierListCreateView,
    SupplierLookupNitView,
    SupplierToggleActiveView,
)

urlpatterns = [
    path("", SupplierListCreateView.as_view(), name="supplier-list-create"),
    path("lookup-nit/", SupplierLookupNitView.as_view(), name="supplier-lookup-nit"),
    path("<uuid:supplier_id>/", SupplierDetailView.as_view(), name="supplier-detail"),
    path("<uuid:supplier_id>/toggle-active/", SupplierToggleActiveView.as_view(), name="supplier-toggle-active"),
]
