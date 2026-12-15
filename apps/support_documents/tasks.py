from __future__ import annotations

from celery import shared_task

from apps.radian.services.matias_client import RadianIntegrationError
from apps.support_documents.models import SupportDocument
from apps.support_documents.services.emission import reconcile_support_document


@shared_task(name="apps.support_documents.tasks.reconcile_pending_support_documents")
def reconcile_pending_support_documents_task():
    """Concilia Documentos Soporte en estado incierto o verificando."""
    docs = SupportDocument.objects.select_related("company").filter(
        status__in=[SupportDocument.STATUS_VERIFYING, SupportDocument.STATUS_PROCESSING]
    )[:50]
    reconciled = 0
    for doc in docs:
        try:
            reconcile_support_document(doc)
            reconciled += 1
        except RadianIntegrationError:
            continue
    return {"reconciled": reconciled}
