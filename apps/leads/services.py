"""Servicios de deduplicación y conversión automática inteligente de prospectos (Leads)."""
from __future__ import annotations

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Lead, LeadActivity


def _clean_digits(value: str | None) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _phone_tail(value: str | None) -> str:
    digits = _clean_digits(value)
    return digits[-10:] if len(digits) >= 10 else ""


def find_reusable_open_lead(*, email: str = "", document_number: str = "", phone: str = "") -> Lead | None:
    """Busca un prospecto abierto (no convertido ni cerrado) para evitar duplicados si retoma el formulario."""
    filters = Q()
    doc_digits = _clean_digits(document_number)
    norm_email = str(email or "").strip().lower()
    phone_10 = _phone_tail(phone)

    if norm_email:
        filters |= Q(email__iexact=norm_email)
    if doc_digits and len(doc_digits) >= 6:
        filters |= Q(document_number=doc_digits)
    if phone_10:
        filters |= Q(phone__endswith=phone_10)

    if not filters:
        return None

    return (
        Lead.objects.select_for_update()
        .filter(filters)
        .exclude(status__in=(Lead.Status.CONVERTED, Lead.Status.CLOSED_LOST))
        .order_by("-last_activity_at", "-created_at")
        .first()
    )


def mark_matching_leads_converted(
    *,
    lead_id=None,
    emails: list[str] | tuple[str, ...] = (),
    document_numbers: list[str] | tuple[str, ...] = (),
    phones: list[str] | tuple[str, ...] = (),
    reason: str = "Pago confirmado / suscripción activada automáticamente.",
    metadata: dict | None = None,
    actor=None,
) -> int:
    """Pasa automáticamente a 'Convertido' y 'Pago completado' todos los prospectos coincidentes."""
    filters = Q()
    if lead_id:
        filters |= Q(pk=lead_id)

    for raw_email in emails:
        norm = str(raw_email or "").strip().lower()
        if norm and "@" in norm:
            filters |= Q(email__iexact=norm)

    for raw_doc in document_numbers:
        doc = _clean_digits(raw_doc)
        if len(doc) >= 6:
            filters |= Q(document_number=doc)

    for raw_phone in phones:
        tail = _phone_tail(raw_phone)
        if tail:
            filters |= Q(phone__endswith=tail)

    if not filters:
        return 0

    now = timezone.now()
    updated_count = 0
    with transaction.atomic():
        matching = list(
            Lead.objects.select_for_update()
            .filter(filters)
            .exclude(status=Lead.Status.CONVERTED, funnel_stage=Lead.FunnelStage.COMPLETED)
        )
        for lead in matching:
            prev_status = lead.status
            prev_stage = lead.funnel_stage
            lead.status = Lead.Status.CONVERTED
            lead.funnel_stage = Lead.FunnelStage.COMPLETED
            lead.last_activity_at = now
            lead.save(update_fields=["status", "funnel_stage", "last_activity_at", "updated_at"])
            LeadActivity.objects.create(
                lead=lead,
                activity_type=LeadActivity.ActivityType.STATUS_CHANGED,
                description=reason,
                metadata={
                    "previous_status": prev_status,
                    "new_status": Lead.Status.CONVERTED,
                    "previous_stage": prev_stage,
                    "new_stage": Lead.FunnelStage.COMPLETED,
                    "automatic": True,
                    **(metadata or {}),
                },
                actor=actor if actor and getattr(actor, "is_authenticated", False) else None,
            )
            updated_count += 1
    return updated_count
