from django.urls import path

from .views import AuditLogListView, PortalActivityListView

urlpatterns = [
    path("activity/", AuditLogListView.as_view(), name="activity-list"),
    path("portal/activity/", PortalActivityListView.as_view(), name="portal-activity-list"),
]
