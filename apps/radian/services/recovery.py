from __future__ import annotations

from typing import Any

from apps.companies.models import Company
from apps.invoicing.models import ContingencyQueueItem, FiscalReviewRequest
from apps.radian.models import RadianDocument, RadianEvent

from .configuration import get_or_create_radian_config
from .events import reconcile_event_status
from .matias_client import RadianIntegrationError


def diagnose_radian_document(doc: RadianDocument) -> dict[str, Any]:
    """Diagnóstico determinístico y lenguaje humano para Smart Recovery RADIAN."""
    config = get_or_create_radian_config(doc.company)
    events = list(doc.events.all())

    if config.last_plan_status == "reception_not_in_plan":
        return {
            "status": "plan_restricted",
            "title": "Módulo de recepción no activo en el plan del proveedor",
            "description": config.last_plan_message
            or "Actualiza el plan comercial del proveedor para continuar recibiendo o transmitiendo eventos.",
            "responsible": "Administrador",
            "action_code": "refresh_config",
            "action_label": "Verificar plan y configuración",
            "can_auto_recover": False,
        }

    if not config.active_event_numbering_id and doc.is_credit_eligible:
        return {
            "status": "missing_numbering",
            "title": "Falta numeración activa para eventos RADIAN",
            "description": "Configura o sincroniza una resolución interna para eventos (tipo 12) en Configuración → RADIAN.",
            "responsible": "Administrador",
            "action_code": "sync_numbering",
            "action_label": "Sincronizar numeración",
            "can_auto_recover": True,
        }

    uncertain_events = [e for e in events if e.status in {RadianEvent.STATUS_UNKNOWN, RadianEvent.STATUS_PROCESSING}]
    if uncertain_events:
        return {
            "status": "reconcile_pending",
            "title": "Verificación automática de estado ante la DIAN",
            "description": "Un evento quedó en estado incierto o en procesamiento. NUVVI puede consultarlo sin duplicarlo.",
            "responsible": "NUVVI",
            "action_code": "reconcile_events",
            "action_label": "Conciliar estado ahora",
            "can_auto_recover": True,
        }

    rejected_events = [e for e in events if e.status == RadianEvent.STATUS_REJECTED]
    if rejected_events:
        first_err = rejected_events[0]
        return {
            "status": "event_rejected",
            "title": f"Evento {first_err.event_code} requiere revisión",
            "description": first_err.last_error_message or first_err.dian_status_message or "La DIAN rechazó el evento.",
            "responsible": "Usuario / Soporte",
            "action_code": "reconcile_events",
            "action_label": "Consultar estado DIAN",
            "can_auto_recover": False,
        }

    if doc.import_status == RadianDocument.IMPORT_FAILED:
        return {
            "status": "import_failed",
            "title": "No se pudo completar la importación del documento",
            "description": doc.status_reason or "Puedes reintentar la importación del CUFE sin afectar documentos ya válidos.",
            "responsible": "NUVVI",
            "action_code": "reimport",
            "action_label": "Reintentar importación",
            "can_auto_recover": True,
        }

    return {
        "status": "healthy",
        "title": "Documento al día",
        "description": "No se detectan bloqueos técnicos ni fiscales pendientes.",
        "responsible": "NUVVI",
        "action_code": "",
        "action_label": "",
        "can_auto_recover": False,
    }


def escalate_to_fiscal_review(
    doc: RadianDocument,
    *,
    user=None,
    reason: str = "",
    problem_code: str = "radian_review_required",
) -> FiscalReviewRequest:
    """Crea o reutiliza una solicitud FiscalReviewRequest para trazabilidad en Smart Resolution."""
    existing = FiscalReviewRequest.objects.filter(
        company=doc.company,
        environment=doc.environment,
        radian_document=doc,
        status__in=[
            FiscalReviewRequest.STATUS_REGISTERED,
            FiscalReviewRequest.STATUS_PENDING_ASSIGNMENT,
            FiscalReviewRequest.STATUS_IN_REVIEW,
            FiscalReviewRequest.STATUS_NEEDS_INFO,
        ],
    ).first()
    if existing:
        return existing

    diag = diagnose_radian_document(doc)
    msg = reason or diag.get("description") or f"Revisión RADIAN para documento {doc.folio or doc.cufe_cude[:16]}"
    ref = f"REV-RAD-{str(doc.id).replace('-', '')[:8].upper()}"
    if FiscalReviewRequest.objects.filter(reference=ref).exists():
        import uuid

        ref = f"REV-RAD-{uuid.uuid4().hex[:8].upper()}"

    return FiscalReviewRequest.objects.create(
        reference=ref,
        company=doc.company,
        environment=doc.environment,
        queue_item=None,
        document_kind=ContingencyQueueItem.KIND_RADIAN,
        radian_document=doc,
        problem_code=problem_code,
        reason=msg,
        diagnostic_snapshot={
            "module": "radian",
            "document_id": str(doc.id),
            "cufe_cude": doc.cufe_cude,
            "folio": doc.folio,
            "radian_state": doc.radian_state,
            "diagnosis": diag,
        },
        requested_by=user,
    )


def recover_pending_radian_events(company: Company | None = None) -> dict[str, int]:
    """Concilia automáticamente eventos UNKNOWN o PROCESSING en segundo plano."""
    qs = RadianEvent.objects.select_related("company", "document").filter(
        status__in=[RadianEvent.STATUS_UNKNOWN, RadianEvent.STATUS_PROCESSING]
    )
    if company is not None:
        qs = qs.filter(company=company)

    reconciled = 0
    errors = 0
    for event in qs[:50]:
        try:
            reconcile_event_status(event.company, event)
            reconciled += 1
        except RadianIntegrationError:
            errors += 1
    return {"reconciled": reconciled, "errors": errors}
