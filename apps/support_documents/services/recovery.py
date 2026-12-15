from __future__ import annotations

import uuid
from typing import Any

from apps.invoicing.models import ContingencyQueueItem, FiscalReviewRequest
from apps.suppliers.models import SupplierProfile
from apps.support_documents.models import SupportDocument

from .configuration import evaluate_ds_readiness


def diagnose_support_document(doc: SupportDocument) -> dict[str, Any]:
    """Diagnóstico determinístico para Smart Resolution en Documento Soporte."""
    if doc.supplier.invoicing_obligation != SupplierProfile.OBLIGATION_NOT_OBLIGATED:
        return {
            "status": "supplier_not_confirmed",
            "title": "Clasificación del proveedor pendiente o incompatible",
            "description": "Confirma que el proveedor no está obligado a facturar en el catálogo de Proveedores.",
            "responsible": "Usuario",
            "action_label": "Revisar proveedor",
            "can_auto_recover": False,
        }

    readiness = evaluate_ds_readiness(doc.company)
    if doc.company.environment == "production" and not readiness["ready_for_production"]:
        return {
            "status": "config_incomplete",
            "title": "Configuración Documento Soporte incompleta",
            "description": " ".join(readiness["missing"]),
            "responsible": "Administrador",
            "action_label": "Completar configuración",
            "can_auto_recover": False,
        }

    if doc.status in {SupportDocument.STATUS_VERIFYING, SupportDocument.STATUS_PROCESSING}:
        return {
            "status": "reconcile_pending",
            "title": "Verificación automática de transmisión",
            "description": "NUVVI consultará el estado del Documento Soporte ante MATIAS sin duplicar el consecutivo.",
            "responsible": "NUVVI",
            "action_label": "Conciliar estado",
            "can_auto_recover": True,
        }

    if doc.status == SupportDocument.STATUS_REJECTED:
        return {
            "status": "rejected",
            "title": "Documento Soporte rechazado por validación",
            "description": doc.last_error or "Revisa los datos fiscales e intenta el reenvío mediante PATCH.",
            "responsible": "Usuario",
            "action_label": "Corregir y reenviar",
            "can_auto_recover": False,
        }

    return {
        "status": "healthy",
        "title": "Documento Soporte al día",
        "description": "No se detectan bloqueos técnicos o fiscales.",
        "responsible": "NUVVI",
        "action_label": "",
        "can_auto_recover": False,
    }


def escalate_support_document_review(doc: SupportDocument, *, user=None, reason: str = "") -> FiscalReviewRequest:
    """Crea o reutiliza una solicitud FiscalReviewRequest para Documento Soporte."""
    existing = FiscalReviewRequest.objects.filter(
        company=doc.company,
        environment=doc.environment,
        problem_code=f"ds_review_{doc.id}",
        status__in=[
            FiscalReviewRequest.STATUS_REGISTERED,
            FiscalReviewRequest.STATUS_PENDING_ASSIGNMENT,
            FiscalReviewRequest.STATUS_IN_REVIEW,
            FiscalReviewRequest.STATUS_NEEDS_INFO,
        ],
    ).first()
    if existing:
        return existing

    diag = diagnose_support_document(doc)
    ref = f"REV-DS-{str(doc.id).replace('-', '')[:8].upper()}"
    if FiscalReviewRequest.objects.filter(reference=ref).exists():
        ref = f"REV-DS-{uuid.uuid4().hex[:8].upper()}"

    return FiscalReviewRequest.objects.create(
        reference=ref,
        company=doc.company,
        environment=doc.environment,
        queue_item=None,
        document_kind=ContingencyQueueItem.KIND_INVOICE,
        problem_code=f"ds_review_{doc.id}",
        reason=reason or diag["description"],
        diagnostic_snapshot={
            "module": "support_documents",
            "support_document_id": str(doc.id),
            "fiscal_number": doc.fiscal_number,
            "cuds": doc.cuds,
            "diagnosis": diag,
        },
        requested_by=user,
    )
