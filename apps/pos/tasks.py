from __future__ import annotations

from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from .models import PosFiscalEmissionAttempt, PosSale


@shared_task(name="pos.process_fiscal_attempt")
def process_pos_fiscal_attempt_task(attempt_id: str):
    from .checkout_services import process_pos_fiscal_attempt

    process_pos_fiscal_attempt(attempt_id)
    return str(attempt_id)


@shared_task(name="pos.reconcile_fiscal_attempt")
def reconcile_pos_fiscal_attempt_task(attempt_id: str):
    from .checkout_services import retry_or_reconcile_pos_fiscal

    attempt = PosFiscalEmissionAttempt.objects.select_related("sale").filter(pk=attempt_id).first()
    if attempt and attempt.sale.fiscal_status == PosSale.FISCAL_UNCERTAIN:
        retry_or_reconcile_pos_fiscal(company=attempt.company, sale_id=str(attempt.sale_id), user=attempt.created_by)
    return str(attempt_id)


def recover_abandoned_pos_attempts() -> dict[str, int]:
    now = timezone.now()
    queued = list(
        PosFiscalEmissionAttempt.objects.filter(
            status=PosFiscalEmissionAttempt.STATUS_QUEUED,
            created_at__lte=now - timedelta(seconds=20),
        ).values_list("pk", flat=True)[:20]
    )
    for attempt_id in queued:
        process_pos_fiscal_attempt_task.delay(str(attempt_id))

    stale_sending = list(
        PosFiscalEmissionAttempt.objects.filter(
            status=PosFiscalEmissionAttempt.STATUS_SENDING,
            updated_at__lte=now - timedelta(minutes=5),
        ).values_list("pk", flat=True)[:20]
    )
    for attempt_id in stale_sending:
        updated = PosFiscalEmissionAttempt.objects.filter(
            pk=attempt_id, status=PosFiscalEmissionAttempt.STATUS_SENDING
        ).update(
            status=PosFiscalEmissionAttempt.STATUS_UNCERTAIN,
            message="Transmisión POS interrumpida; requiere conciliación antes de reintentar.",
            updated_at=now,
        )
        if updated:
            att = PosFiscalEmissionAttempt.objects.filter(pk=attempt_id).first()
            if att:
                PosSale.objects.filter(id=att.sale_id, fiscal_status=PosSale.FISCAL_PROCESSING).update(
                    fiscal_status=PosSale.FISCAL_UNCERTAIN,
                    last_fiscal_error="Transmisión POS interrumpida; pendiente de conciliación.",
                    updated_at=now,
                )

    uncertain = list(
        PosFiscalEmissionAttempt.objects.filter(
            status=PosFiscalEmissionAttempt.STATUS_UNCERTAIN,
            simulated=False,
            updated_at__lte=now - timedelta(minutes=2),
        ).values_list("pk", flat=True)[:20]
    )
    for attempt_id in uncertain:
        reconcile_pos_fiscal_attempt_task.delay(str(attempt_id))

    return {"pos_queued": len(queued), "pos_stale_sending": len(stale_sending), "pos_uncertain": len(uncertain)}
