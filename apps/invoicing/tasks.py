"""Tareas duraderas de emisión electrónica.

El endpoint `issue` sólo encola; el worker transmite. Beat recupera intentos
abandonados (reinicios de Redis/worker/Django) sin reenviar documentos inciertos.
"""
from celery import shared_task

from .models import InvoiceEmissionAttempt, SalesInvoice


@shared_task(name="invoicing.process_emission_attempt")
def process_emission_attempt(attempt_id):
    from .emission import process_attempt

    process_attempt(str(attempt_id))
    return str(attempt_id)


@shared_task(name="invoicing.reconcile_emission_attempt")
def reconcile_emission_attempt(attempt_id):
    from .emission import reconcile_attempt

    reconcile_attempt(str(attempt_id))
    return str(attempt_id)


@shared_task(name="invoicing.process_note_emission_attempt")
def process_note_emission_attempt(attempt_id):
    from .notes_emission import process_note_attempt

    process_note_attempt(str(attempt_id))
    return str(attempt_id)


@shared_task(name="invoicing.reconcile_note_emission_attempt")
def reconcile_note_emission_attempt(attempt_id):
    from .notes_emission import reconcile_note_attempt

    reconcile_note_attempt(str(attempt_id))
    return str(attempt_id)


@shared_task(name="invoicing.recover_invoice_documents")
def recover_invoice_documents_task(invoice_id, regenerate=False):
    from .documents import recover_invoice_documents
    from .models import SalesInvoice
    from .notifications import auto_send_invoice_email

    invoice = SalesInvoice.objects.get(pk=invoice_id)
    recover_invoice_documents(invoice, regenerate=regenerate)
    auto_send_invoice_email(invoice)
    return str(invoice_id)


@shared_task(name="invoicing.send_invoice_email")
def send_invoice_email_task(delivery_id):
    from .notifications import send_delivery

    delivery = send_delivery(str(delivery_id))
    return {"delivery_id": str(delivery.pk), "status": delivery.status}


@shared_task(name="invoicing.recover_emissions")
def recover_emissions():
    from datetime import timedelta

    from django.utils import timezone

    now = timezone.now()
    # Intentos encolados que nunca fueron reclamados (p. ej. Redis o worker reiniciado).
    queued = list(
        InvoiceEmissionAttempt.objects.filter(
            status=InvoiceEmissionAttempt.STATUS_QUEUED,
            created_at__lte=now - timedelta(seconds=20),
        ).values_list("pk", flat=True)[:20]
    )
    for attempt_id in queued:
        process_emission_attempt.delay(str(attempt_id))

    # Intentos que quedaron "enviando" por un crash: no se reenvían; pasan a incierto.
    stale_sending = list(
        InvoiceEmissionAttempt.objects.filter(
            status=InvoiceEmissionAttempt.STATUS_SENDING,
            updated_at__lte=now - timedelta(minutes=5),
        ).values_list("pk", flat=True)[:20]
    )
    for attempt_id in stale_sending:
        updated = InvoiceEmissionAttempt.objects.filter(
            pk=attempt_id, status=InvoiceEmissionAttempt.STATUS_SENDING
        ).update(
            status=InvoiceEmissionAttempt.STATUS_UNCERTAIN,
            message="Transmisión interrumpida; requiere conciliación antes de reintentar.",
            updated_at=now,
        )
        if updated:
            attempt = InvoiceEmissionAttempt.objects.filter(pk=attempt_id).first()
            if attempt:
                SalesInvoice.objects.filter(
                    pk=attempt.invoice_id, status=SalesInvoice.STATUS_SENDING
                ).update(
                    status=SalesInvoice.STATUS_UNCERTAIN,
                    last_error="Transmisión interrumpida; consulta el estado del documento.",
                    updated_at=now,
                )

    # Consulta (no reenvía) los documentos inciertos para intentar resolverlos.
    uncertain = list(
        InvoiceEmissionAttempt.objects.filter(
            status=InvoiceEmissionAttempt.STATUS_UNCERTAIN,
            simulated=False,
            updated_at__lte=now - timedelta(minutes=2),
        ).values_list("pk", flat=True)[:20]
    )
    for attempt_id in uncertain:
        reconcile_emission_attempt.delay(str(attempt_id))

    from apps.pos.tasks import recover_abandoned_pos_attempts

    pos_recovery = recover_abandoned_pos_attempts()

    return {
        "queued": len(queued),
        "stale_sending": len(stale_sending),
        "uncertain": len(uncertain),
        **pos_recovery,
    }


@shared_task(name="invoicing.monitor_fiscal_health")
def monitor_fiscal_health_task():
    from .contingency_monitor import FiscalHealthMonitor

    results = {}
    for env_name in ("sandbox", "production"):
        results[env_name] = FiscalHealthMonitor.check_matias_connectivity(env_name)
    return results


@shared_task(name="invoicing.process_contingency_queue")
def process_contingency_queue_task(batch_size: int = 20, environment: str | None = None):
    from datetime import timedelta
    from django.utils import timezone
    from .contingency_queue import AutomaticTransmissionQueue
    from .models import MatiasWebhookEvent
    from .views_contingency import MatiasWebhookView

    stats = AutomaticTransmissionQueue.process_due_items(
        batch_size=batch_size,
        environment=environment,
        worker_id="celery-contingency",
    )

    # Recover any pending webhook events that missed async worker execution
    cutoff = timezone.now() - timedelta(seconds=60)
    stale_events = list(
        MatiasWebhookEvent.objects.filter(
            processing_status=MatiasWebhookEvent.STATUS_RECEIVED,
            received_at__lte=cutoff,
        ).values_list("id", flat=True)[:20]
    )
    for ev_id in stale_events:
        ev = MatiasWebhookEvent.objects.filter(pk=ev_id).first()
        if ev:
            data = (ev.payload or {}).get("data") if isinstance((ev.payload or {}).get("data"), dict) else {}
            MatiasWebhookView._process_webhook_event(ev, ev.event_type, ev.document_uuid, data)
    stats["webhooks_recovered"] = len(stale_events)
    return stats


@shared_task(name="invoicing.process_matias_webhook_event")
def process_matias_webhook_event_task(event_id: str):
    from .models import MatiasWebhookEvent
    from .views_contingency import MatiasWebhookView

    ev = MatiasWebhookEvent.objects.filter(pk=event_id).first()
    if not ev or ev.processing_status == MatiasWebhookEvent.STATUS_PROCESSED:
        return {"status": "skipped"}
    data = (ev.payload or {}).get("data") if isinstance((ev.payload or {}).get("data"), dict) else {}
    MatiasWebhookView._process_webhook_event(ev, ev.event_type, ev.document_uuid, data)
    return {"status": ev.processing_status}


@shared_task(name="invoicing.recover_contingency_item")
def recover_contingency_item_task(item_id: str, force: bool = False):
    from .contingency_queue import DocumentRecoveryService

    return DocumentRecoveryService.recover_item(item_id, force=force, worker_id="celery-manual")
