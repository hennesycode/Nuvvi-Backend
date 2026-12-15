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

    return {
        "queued": len(queued),
        "stale_sending": len(stale_sending),
        "uncertain": len(uncertain),
    }
