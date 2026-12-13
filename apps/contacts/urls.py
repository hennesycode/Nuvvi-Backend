from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import CommercialContactViewSet, PortalCatalogsView

router = DefaultRouter()
router.register(r"portal/contacts", CommercialContactViewSet, basename="portal-contact")

urlpatterns = [
    path("portal/catalogs/", PortalCatalogsView.as_view(), name="portal-catalogs"),
] + router.urls
