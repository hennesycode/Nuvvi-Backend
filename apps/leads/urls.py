from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import LeadAdminViewSet, PublicLeadCaptureView

router = DefaultRouter()
router.register(r"leads", LeadAdminViewSet, basename="lead")

urlpatterns = [
    path("public/leads/", PublicLeadCaptureView.as_view(), name="public-lead-capture"),
    path("", include(router.urls)),
]
