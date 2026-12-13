from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import AttributeViewSet, BrandViewSet, CatalogsView, CategoryViewSet, InitializeView, LocationViewSet, ProductViewSet, SettingsView, UnitViewSet, ValidationView, WarehouseViewSet
from .views import StockBalanceViewSet, StockMovementViewSet, StockKardexView, StockTransferViewSet

router = DefaultRouter()
router.register("categories", CategoryViewSet, basename="inventory-category")
router.register("brands", BrandViewSet, basename="inventory-brand")
router.register("warehouses", WarehouseViewSet, basename="inventory-warehouse")
router.register("locations", LocationViewSet, basename="inventory-location")
router.register("attributes", AttributeViewSet, basename="inventory-attribute")
router.register("units", UnitViewSet, basename="inventory-unit")
router.register("products", ProductViewSet, basename="inventory-product")
router.register("stock-balances", StockBalanceViewSet, basename="inventory-stock-balance")
router.register("stock-movements", StockMovementViewSet, basename="inventory-stock-movement")
router.register("stock-transfers", StockTransferViewSet, basename="inventory-stock-transfer")

urlpatterns = [
    path("stock-kardex/", StockKardexView.as_view(), name="inventory-stock-kardex"),
    path("settings/", SettingsView.as_view(), name="inventory-settings"),
    path("settings/initialize/", InitializeView.as_view(), name="inventory-initialize"),
    path("catalogs/", CatalogsView.as_view(), name="inventory-catalogs"),
    path("validate/", ValidationView.as_view(), name="inventory-validate"),
] + router.urls
