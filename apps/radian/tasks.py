from __future__ import annotations

from celery import shared_task

from apps.radian.models import RadianCompanyConfig, RadianDeadline
from apps.radian.services.deadlines import sync_document_deadline
from apps.radian.services.mailbox import sync_mailbox_messages
from apps.radian.services.matias_client import RadianIntegrationError
from apps.radian.services.recovery import recover_pending_radian_events
from apps.radian.services.synchronization import sync_issued_credit_invoices, sync_received_documents


@shared_task(name="apps.radian.tasks.sync_radian_companies")
def sync_radian_companies_task():
    """Sincroniza recepciones, buzón y facturas a crédito emitidas para empresas activas."""
    configs = RadianCompanyConfig.objects.select_related("company").filter(is_enabled=True)
    processed = 0
    for cfg in configs:
        try:
            sync_received_documents(cfg.company, limit=20, include_details=False)
            sync_mailbox_messages(cfg.company, limit=20)
            sync_issued_credit_invoices(cfg.company)
            processed += 1
        except RadianIntegrationError:
            continue
    return {"processed": processed}


@shared_task(name="apps.radian.tasks.reconcile_radian_events")
def reconcile_radian_events_task():
    """Concilia eventos RADIAN en estado incierto o en procesamiento."""
    return recover_pending_radian_events()


@shared_task(name="apps.radian.tasks.refresh_radian_deadlines")
def refresh_radian_deadlines_task():
    """Actualiza el estado de plazos de 3 días hábiles colombianos."""
    deadlines = RadianDeadline.objects.select_related("document").prefetch_related("document__events").exclude(
        status="resolved"
    )
    updated = 0
    for dl in deadlines[:200]:
        sync_document_deadline(dl.document)
        updated += 1
    return {"updated": updated}
