from django.urls import path

from .views import (
    AdjustmentNoteEmitView,
    AdjustmentNoteListCreateView,
    SupportDocumentAdminOverviewView,
    SupportDocumentCloneView,
    SupportDocumentConfigView,
    SupportDocumentDetailView,
    SupportDocumentEmitView,
    SupportDocumentEscalateView,
    SupportDocumentFileDownloadView,
    SupportDocumentListCreateView,
    SupportDocumentReconcileView,
    SupportDocumentSendEmailView,
    SupportDocumentZipDownloadView,
    WeeklyOperationsGroupView,
    WeeklyOperationsView,
)

urlpatterns = [
    path("config/", SupportDocumentConfigView.as_view(), name="ds-config"),
    path("documents/", SupportDocumentListCreateView.as_view(), name="ds-list-create"),
    path("documents/<uuid:document_id>/", SupportDocumentDetailView.as_view(), name="ds-detail"),
    path("documents/<uuid:document_id>/emit/", SupportDocumentEmitView.as_view(), name="ds-emit"),
    path("documents/<uuid:document_id>/reconcile/", SupportDocumentReconcileView.as_view(), name="ds-reconcile"),
    path("documents/<uuid:document_id>/clone/", SupportDocumentCloneView.as_view(), name="ds-clone"),
    path("documents/<uuid:document_id>/escalate/", SupportDocumentEscalateView.as_view(), name="ds-escalate"),
    path("documents/<uuid:document_id>/zip/", SupportDocumentZipDownloadView.as_view(), name="ds-zip"),
    path("documents/<uuid:document_id>/send-email/", SupportDocumentSendEmailView.as_view(), name="ds-send-email"),
    path("files/<uuid:file_id>/download/", SupportDocumentFileDownloadView.as_view(), name="ds-file-download"),
    path("operations/", WeeklyOperationsView.as_view(), name="ds-operations"),
    path("operations/group/", WeeklyOperationsGroupView.as_view(), name="ds-operations-group"),
    path("adjustment-notes/", AdjustmentNoteListCreateView.as_view(), name="ds-na-list-create"),
    path("adjustment-notes/<uuid:note_id>/emit/", AdjustmentNoteEmitView.as_view(), name="ds-na-emit"),
    path("admin/overview/", SupportDocumentAdminOverviewView.as_view(), name="ds-admin-overview"),
]
