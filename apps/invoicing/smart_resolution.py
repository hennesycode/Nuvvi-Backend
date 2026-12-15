from __future__ import annotations

import logging
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.billing.models import DigitalCertificateRecord, SubscriptionModuleBalance
from apps.dian.matias_service import get_connection
from apps.subscriptions.models import Subscription

from .models import (
    ContingencyQueueItem,
    ElectronicNote,
    ElectronicNoteEmailDelivery,
    ElectronicNoteEmissionAttempt,
    FiscalReviewRequest,
    InvoiceEmailDelivery,
    InvoiceEmissionAttempt,
    InvoiceFiscalPreparation,
    NumberingRangeSnapshot,
    SalesInvoice,
)

logger = logging.getLogger(__name__)


class SmartResolutionService:
    """Deterministic diagnostic and safe-resolution engine for Smart Recovery."""

    RESPONSIBLE_LABELS = {
        "nuvvi": "NUVVI está resolviendo",
        "user": "Tu intervención es necesaria",
        "admin": "Requiere administrador",
        "support": "Revisión técnica requerida",
    }

    @classmethod
    def _get_counters(cls, item: ContingencyQueueItem) -> dict[str, int]:
        meta = item.metadata or {}
        tx = int(meta.get("transmission_attempts", min(item.retry_count or 0, item.max_retries or 12)))
        rec = int(meta.get("reconciliation_checks", 0))
        diag = int(meta.get("diagnostic_runs", 0))
        return {
            "transmission_attempts": min(tx, item.max_retries or 12),
            "reconciliation_checks": rec,
            "diagnostic_runs": diag,
        }

    @classmethod
    def _append_history(cls, item: ContingencyQueueItem, *, action: str, outcome: str, detail: str) -> None:
        meta = dict(item.metadata or {})
        history = list(meta.get("resolution_history") or [])
        history.append(
            {
                "at": timezone.now().isoformat(),
                "action": action,
                "outcome": outcome,
                "detail": detail[:300],
            }
        )
        meta["resolution_history"] = history[-15:]
        item.metadata = meta

    @classmethod
    def build_real_timeline(cls, item: ContingencyQueueItem) -> list[dict[str, Any]]:
        """Builds a 100% factual timeline from actual DB records (never fabricates steps)."""
        inv = item.invoice if item.invoice_id else None
        note = item.note if item.note_id else None
        doc = inv or note
        doc_status = getattr(doc, "status", "")

        attempt = None
        if inv is not None:
            attempt = (
                InvoiceEmissionAttempt.objects.filter(pk=item.attempt_id).first()
                if item.attempt_id
                else inv.emission_attempts.order_by("-attempt_number").first()
            )
        elif note is not None:
            attempt = (
                ElectronicNoteEmissionAttempt.objects.filter(pk=item.attempt_id).first()
                if item.attempt_id
                else note.emission_attempts.order_by("-attempt_number").first()
            )

        if attempt is not None:
            attempt_step = {
                "key": "emission_attempt",
                "label": "Solicitud de emisión procesada",
                "state": "done",
                "timestamp": attempt.created_at.isoformat() if attempt.created_at else None,
            }
        else:
            attempt_step = {
                "key": "emission_attempt",
                "label": "Registro de emisión no encontrado",
                "state": "failed",
                "timestamp": None,
            }

        is_validated = doc_status in (SalesInvoice.STATUS_VALIDATED, ElectronicNote.STATUS_VALIDATED)
        is_rejected = doc_status in (SalesInvoice.STATUS_REJECTED, ElectronicNote.STATUS_REJECTED)

        if is_validated:
            verif_state = "done"
        elif item.status in (
            ContingencyQueueItem.STATUS_PENDING_RECONCILIATION,
            ContingencyQueueItem.STATUS_PROCESSING,
            ContingencyQueueItem.STATUS_RETRYING,
        ):
            verif_state = "current"
        elif attempt is None or item.status == ContingencyQueueItem.STATUS_REQUIRES_ATTENTION:
            verif_state = "pending"
        else:
            verif_state = "pending"

        email_sent = False
        email_ts = None
        if inv is not None:
            sent_del = InvoiceEmailDelivery.objects.filter(invoice=inv, status="sent").order_by("-created_at").first()
            if sent_del:
                email_sent = True
                email_ts = sent_del.created_at.isoformat() if sent_del.created_at else None
        elif note is not None:
            sent_del = ElectronicNoteEmailDelivery.objects.filter(note=note, status="sent").order_by("-created_at").first()
            if sent_del:
                email_sent = True
                email_ts = sent_del.created_at.isoformat() if sent_del.created_at else None

        return [
            {
                "key": "registered",
                "label": "Operación registrada",
                "state": "done" if doc is not None else "failed",
                "timestamp": doc.created_at.isoformat() if doc and getattr(doc, "created_at", None) else (
                    item.created_at.isoformat() if item.created_at else None
                ),
            },
            attempt_step,
            {
                "key": "verification",
                "label": "Verificación automática de estado",
                "state": verif_state,
                "timestamp": item.last_checked_at.isoformat() if item.last_checked_at else None,
            },
            {
                "key": "validated",
                "label": "Validación electrónica",
                "state": "done" if is_validated else ("failed" if is_rejected else "pending"),
                "timestamp": item.regularized_at.isoformat() if item.regularized_at else None,
            },
            {
                "key": "delivery",
                "label": "Entrega al comprador",
                "state": "done" if email_sent else "pending",
                "timestamp": email_ts,
            },
        ]

    @classmethod
    def diagnose(cls, item: ContingencyQueueItem, *, include_technical: bool = False) -> dict[str, Any]:
        inv = item.invoice if item.invoice_id else None
        note = item.note if item.note_id else None
        doc = inv or note
        doc_status = getattr(doc, "status", "")
        counters = cls._get_counters(item)

        attempt = None
        if inv is not None:
            attempt = (
                InvoiceEmissionAttempt.objects.filter(pk=item.attempt_id).first()
                if item.attempt_id
                else inv.emission_attempts.order_by("-attempt_number").first()
            )
        elif note is not None:
            attempt = (
                ElectronicNoteEmissionAttempt.objects.filter(pk=item.attempt_id).first()
                if item.attempt_id
                else note.emission_attempts.order_by("-attempt_number").first()
            )

        err_code = (item.last_error_code or "").upper()
        err_msg = item.last_error_message or ""
        err_upper = err_msg.upper()
        is_validated = doc_status in (SalesInvoice.STATUS_VALIDATED, ElectronicNote.STATUS_VALIDATED)
        has_fiscal_number = bool(
            (inv and inv.fiscal_number) or (note and note.full_number)
        )
        was_sent_or_remote = bool(
            (attempt and attempt.matias_uuid)
            or getattr(doc, "sent_at", None)
            or has_fiscal_number
        )

        # Default structure
        code = "PENDING_VERIFICATION"
        title = "En seguimiento automático"
        explanation = "Tus datos están guardados de forma segura. NUVVI está gestionando la operación automáticamente."
        severity = "info"
        can_auto_resolve = True
        responsible = "nuvvi"
        recommended_action = {"id": "check_status", "label": "Consultar estado", "variant": "primary"}
        allowed_actions = [
            {"id": "run_diagnostic", "label": "Ejecutar diagnóstico", "variant": "secondary"},
            {"id": "check_status", "label": "Consultar estado", "variant": "primary"},
        ]

        # Case 1: Already validated -> sync queue
        if is_validated:
            code = "VALIDATED_NEEDS_SYNC"
            title = "Documento validado pendiente de cierre"
            explanation = "El documento ya cuenta con validación electrónica. NUVVI actualizará su estado en la cola."
            severity = "info"
            can_auto_resolve = True
            responsible = "nuvvi"
            recommended_action = {"id": "check_status", "label": "Sincronizar estado", "variant": "primary"}
            allowed_actions = [recommended_action]

        # Case 2: Missing emission attempt (like FEV901)
        elif attempt is None:
            if not was_sent_or_remote:
                code = "MISSING_EMISSION_ATTEMPT_SAFE"
                title = "Registro de emisión no encontrado"
                explanation = (
                    "Tus datos comerciales están guardados correctamente y no hay evidencia de transmisión previa. "
                    "NUVVI puede recuperar la operación de forma segura y programar su emisión."
                )
                severity = "warning"
                can_auto_resolve = True
                responsible = "nuvvi"
                recommended_action = {"id": "recover_operation", "label": "Recuperar operación", "variant": "primary"}
                allowed_actions = [
                    {"id": "run_diagnostic", "label": "Ejecutar diagnóstico", "variant": "secondary"},
                    recommended_action,
                ]
            else:
                code = "MISSING_EMISSION_ATTEMPT_UNCERTAIN"
                title = "Inconsistencia en registro de emisión"
                explanation = (
                    "El documento presenta indicios de envío previo sin registro de intento asociado. "
                    "Por seguridad fiscal no se retransmitirá automáticamente hasta revisión de soporte."
                )
                severity = "error"
                can_auto_resolve = False
                responsible = "support"
                recommended_action = {"id": "request_support", "label": "Solicitar revisión", "variant": "primary"}
                allowed_actions = [
                    {"id": "run_diagnostic", "label": "Ejecutar diagnóstico", "variant": "secondary"},
                    recommended_action,
                ]

        # Case 3: Quota exhausted
        elif "CUPO" in err_upper or "QUOTA" in err_code:
            code = "QUOTA_EXHAUSTED"
            title = "Cupo de facturación agotado"
            explanation = "La empresa no cuenta con cupo disponible para completar la emisión electrónica."
            severity = "warning"
            can_auto_resolve = False
            responsible = "admin"
            recommended_action = {
                "id": "manage_subscription",
                "label": "Gestionar suscripción",
                "variant": "primary",
                "target_route": "/app/empresa/suscripcion",
            }
            allowed_actions = [
                {"id": "run_diagnostic", "label": "Ejecutar diagnóstico", "variant": "secondary"},
                recommended_action,
            ]

        # Case 4: Certificate expired / invalid
        elif "CERTIFICAT" in err_upper or "CERTIFICAD" in err_upper:
            code = "CERTIFICATE_EXPIRED"
            title = "Certificado digital vencido o pendiente"
            explanation = "El certificado de firma digital requiere renovación o actualización para continuar emitiendo."
            severity = "error"
            can_auto_resolve = False
            responsible = "admin"
            recommended_action = {
                "id": "update_certificate",
                "label": "Actualizar certificado",
                "variant": "primary",
                "target_route": "/app/empresa/configuracion?tab=certificate",
            }
            allowed_actions = [
                {"id": "run_diagnostic", "label": "Ejecutar diagnóstico", "variant": "secondary"},
                recommended_action,
            ]

        # Case 5: Numbering / Resolution expired or exhausted
        elif "RESOLU" in err_upper or "RANGO" in err_upper or "NUMERA" in err_upper:
            code = "RESOLUTION_EXPIRED"
            title = "Numeración o resolución DIAN vencida"
            explanation = "La resolución de numeración autorizada venció o agotó su rango disponible."
            severity = "error"
            can_auto_resolve = False
            responsible = "admin"
            recommended_action = {
                "id": "configure_numbering",
                "label": "Configurar numeración",
                "variant": "primary",
                "target_route": "/app/empresa/configuracion?tab=numbering",
            }
            allowed_actions = [
                {"id": "run_diagnostic", "label": "Ejecutar diagnóstico", "variant": "secondary"},
                recommended_action,
            ]

        # Case 6: MATIAS auth / connection error
        elif item.failure_category == "config_error" or "TOKEN" in err_code or "401" in err_code:
            code = "PROVIDER_AUTH_ERROR"
            title = "Conexión fiscal pendiente de renovación"
            explanation = "Se requiere renovar la autorización de conexión del proveedor fiscal antes de reintentar."
            severity = "error"
            can_auto_resolve = False
            responsible = "admin"
            recommended_action = {
                "id": "configure_numbering",
                "label": "Revisar configuración fiscal",
                "variant": "primary",
                "target_route": "/app/empresa/configuracion?tab=dian",
            }
            allowed_actions = [
                {"id": "run_diagnostic", "label": "Ejecutar diagnóstico", "variant": "secondary"},
                recommended_action,
            ]

        # Case 7: Fiscal / data rejection (422) -> User must fix customer or invoice
        elif item.failure_category == "fiscal_rejected" or doc_status in (
            SalesInvoice.STATUS_REJECTED,
            ElectronicNote.STATUS_REJECTED,
        ):
            is_customer_issue = any(
                kw in err_upper for kw in ("CLIENTE", "ADQUIRIENTE", "CUSTOMER", "NIT", "IDENTIFICACION", "EMAIL", "CORREO")
            )
            code = "CLIENT_DATA_ERROR" if is_customer_issue else "INVOICE_DATA_ERROR"
            title = "Datos del cliente por corregir" if is_customer_issue else "Datos de la factura por corregir"
            explanation = (
                "La validación fiscal detectó información pendiente o inconsistente en el documento. "
                "Corrige los datos señalados para volver a emitir."
            )
            severity = "warning"
            can_auto_resolve = False
            responsible = "user"
            target_route = f"/app/facturacion/nueva?draft={inv.id}" if inv is not None else "/app/facturacion"
            recommended_action = {
                "id": "fix_invoice",
                "label": "Corregir datos" if is_customer_issue else "Corregir factura",
                "variant": "primary",
                "target_route": target_route,
            }
            allowed_actions = [
                {"id": "run_diagnostic", "label": "Ejecutar diagnóstico", "variant": "secondary"},
                recommended_action,
            ]

        # Case 8: Exhausted transmission retries on transient / uncertain error
        elif counters["transmission_attempts"] >= (item.max_retries or 12):
            if attempt.matias_uuid:
                code = "PERSISTENT_UNCERTAIN_STATE"
                title = "Estado fiscal incierto persistente"
                explanation = (
                    "El documento ya fue enviado y NUVVI continúa verificando su estado oficial. "
                    "Por seguridad fiscal no se generará un duplicado."
                )
                severity = "warning"
                can_auto_resolve = False
                responsible = "support"
                recommended_action = {"id": "check_status", "label": "Consultar estado", "variant": "primary"}
                allowed_actions = [
                    {"id": "run_diagnostic", "label": "Ejecutar diagnóstico", "variant": "secondary"},
                    {"id": "request_support", "label": "Solicitar revisión", "variant": "secondary"},
                    recommended_action,
                ]
            else:
                code = "RETRIES_EXHAUSTED"
                title = "Reintentos automáticos completados"
                explanation = (
                    "Se alcanzó el límite de reintentos automáticos tras demoras del servicio. "
                    "Puedes ejecutar un diagnóstico para reanudar de forma segura."
                )
                severity = "warning"
                can_auto_resolve = True
                responsible = "nuvvi"
                recommended_action = {"id": "resume_processing", "label": "Reanudar procesamiento", "variant": "primary"}
                allowed_actions = [
                    {"id": "run_diagnostic", "label": "Ejecutar diagnóstico", "variant": "secondary"},
                    recommended_action,
                ]

        # Case 9: Standard transient / DIAN / verification
        else:
            if attempt.matias_uuid or item.status == ContingencyQueueItem.STATUS_PENDING_RECONCILIATION:
                code = "PENDING_RESPONSE_VERIFICATION"
                title = "Pendiente de confirmación oficial"
                explanation = "El documento está guardado de forma segura. NUVVI está consultando automáticamente su estado."
                severity = "info"
            else:
                code = "TRANSIENT_SERVICE_DELAY"
                title = "Demora temporal del servicio"
                explanation = "Tus datos están guardados de forma segura. NUVVI completará la emisión automáticamente."
                severity = "info"
            can_auto_resolve = True
            responsible = "nuvvi"
            recommended_action = {"id": "check_status", "label": "Consultar estado", "variant": "primary"}
            allowed_actions = [
                {"id": "run_diagnostic", "label": "Ejecutar diagnóstico", "variant": "secondary"},
                recommended_action,
            ]

        active_review = (
            FiscalReviewRequest.objects.filter(queue_item=item)
            .exclude(status__in=[FiscalReviewRequest.STATUS_RESOLVED, FiscalReviewRequest.STATUS_CLOSED])
            .select_related("assigned_to", "requested_by")
            .order_by("-created_at")
            .first()
        )
        review_data = None
        effective_resp_label = cls.RESPONSIBLE_LABELS[responsible]
        if active_review is not None:
            review_data = {
                "id": str(active_review.id),
                "reference": active_review.reference,
                "status": active_review.status,
                "status_label": active_review.get_status_display(),
                "priority": active_review.priority,
                "assigned_to_name": (
                    active_review.assigned_to.full_name or active_review.assigned_to.email
                    if active_review.assigned_to_id
                    else None
                ),
                "resolution_notes": active_review.resolution_notes,
                "created_at": active_review.created_at.isoformat() if active_review.created_at else None,
            }
            effective_resp_label = f"{active_review.get_status_display()} · {active_review.reference}"
            if responsible == "support" and recommended_action["id"] == "request_support":
                recommended_action = {"id": "view_review_request", "label": "Ver solicitud", "variant": "primary"}
                allowed_actions = [
                    a for a in allowed_actions if a["id"] != "request_support"
                ] + [recommended_action]

        result = {
            "problem_code": code,
            "problem_title": title,
            "explanation": explanation,
            "severity": severity,
            "can_auto_resolve": can_auto_resolve,
            "responsible": responsible,
            "responsible_label": effective_resp_label,
            "recommended_action": recommended_action,
            "allowed_actions": allowed_actions,
            "resolution_status": (item.metadata or {}).get("resolution_status", "pending"),
            "next_check_at": item.next_retry_at.isoformat() if item.next_retry_at else None,
            "document_saved": doc is not None,
            "document_issued": is_validated,
            "review_request": review_data,
            "last_diagnostic": (item.metadata or {}).get("last_diagnostic"),
            "evidence": {
                "has_attempt": attempt is not None,
                "has_remote_id": bool(attempt and attempt.matias_uuid),
                "has_fiscal_number": has_fiscal_number,
            },
        }

        if include_technical:
            result["technical_details"] = {
                "error_code": item.last_error_code,
                "error_message": item.last_error_message,
                "attempt_id": str(attempt.pk) if attempt else None,
                "attempt_status": attempt.status if attempt else None,
                "remote_uuid": attempt.matias_uuid if attempt else "",
                "transmission_attempts": counters["transmission_attempts"],
                "max_transmission_attempts": item.max_retries or 12,
                "reconciliation_checks": counters["reconciliation_checks"],
                "diagnostic_runs": counters["diagnostic_runs"],
                "next_retry_at": item.next_retry_at.isoformat() if item.next_retry_at else None,
                "queue_status": item.status,
                "resolution_history": list((item.metadata or {}).get("resolution_history") or []),
            }

        return result

    @classmethod
    def execute_action(
        cls,
        item: ContingencyQueueItem,
        action: str,
        *,
        actor=None,
        company=None,
    ) -> dict[str, Any]:
        from .contingency_queue import ContingencyEngine, DocumentRecoveryService
        from .emission import InvoiceFiscalPreparation as PrepModel

        diag = cls.diagnose(item, include_technical=True)
        now = timezone.now()

        if action == "run_diagnostic":
            from .contingency_monitor import FiscalHealthMonitor

            prev_code = ((item.metadata or {}).get("last_diagnostic") or {}).get("problem_code")
            checks_performed = [
                {
                    "check": "Documento comercial en base de datos",
                    "result": "Guardado correctamente" if diag["document_saved"] else "No encontrado",
                    "ok": diag["document_saved"],
                },
                {
                    "check": "Registro de intento de emisión",
                    "result": "Encontrado" if diag["evidence"]["has_attempt"] else "No encontrado",
                    "ok": diag["evidence"]["has_attempt"],
                },
                {
                    "check": "Identificadores de transmisión previos",
                    "result": (
                        "Con número fiscal o ID remoto"
                        if (diag["evidence"]["has_fiscal_number"] or diag["evidence"]["has_remote_id"])
                        else "Sin transmisión previa registrada"
                    ),
                    "ok": not (
                        not diag["evidence"]["has_attempt"]
                        and (diag["evidence"]["has_fiscal_number"] or diag["evidence"]["has_remote_id"])
                    ),
                },
            ]

            health = FiscalHealthMonitor.get_status_summary(item.environment, company=company)
            checks_performed.append(
                {
                    "check": "Disponibilidad del servicio fiscal",
                    "result": health.get("overall_status", "operational"),
                    "ok": health.get("overall_status") == "operational",
                }
            )

            # If remote UUID exists, safely reconcile before finalizing diagnosis
            if diag["evidence"]["has_remote_id"]:
                DocumentRecoveryService.recover_item(item.id, force=True, actor=actor, worker_id=f"diag:{getattr(actor, 'id', 'sys')}")
                item.refresh_from_db()
                diag = cls.diagnose(item, include_technical=True)

            if diag["problem_code"] == "VALIDATED_NEEDS_SYNC":
                ContingencyEngine.mark_regularized_for_document(invoice=item.invoice, note=item.note)
                item.refresh_from_db()
                diag = cls.diagnose(item, include_technical=True)
                outcome_msg = "El documento ya estaba validado y fue regularizado automáticamente."
                found_new_info = True
            else:
                found_new_info = bool(prev_code and prev_code != diag["problem_code"]) or prev_code is None
                if not found_new_info:
                    outcome_msg = f"Diagnóstico completado sin cambios nuevos: {diag['problem_title']}. {diag['explanation']}"
                else:
                    outcome_msg = f"Diagnóstico identificado: {diag['problem_title']}. Acción recomendada: {diag['recommended_action']['label']}."

            meta = dict(item.metadata or {})
            meta["diagnostic_runs"] = int(meta.get("diagnostic_runs", 0)) + 1
            meta["last_diagnostic"] = {
                "diagnosed_at": now.isoformat(),
                "problem_code": diag["problem_code"],
                "problem_title": diag["problem_title"],
                "responsible_label": diag["responsible_label"],
                "recommended_action_label": diag["recommended_action"]["label"],
                "checks_performed": checks_performed,
                "outcome_message": outcome_msg,
                "found_new_info": found_new_info,
            }
            item.metadata = meta
            cls._append_history(
                item,
                action="run_diagnostic",
                outcome=diag["problem_code"],
                detail=outcome_msg,
            )
            item.save(update_fields=["metadata", "updated_at"])
            return {
                "status": "diagnosed",
                "detail": outcome_msg,
                "last_diagnostic": meta["last_diagnostic"],
                "diagnosis": cls.diagnose(item, include_technical=True),
            }

        if action == "recover_operation":
            if diag["problem_code"] == "VALIDATED_NEEDS_SYNC":
                ContingencyEngine.mark_regularized_for_document(invoice=item.invoice, note=item.note)
                return {"status": "regularized"}

            if diag["problem_code"] != "MISSING_EMISSION_ATTEMPT_SAFE" or not item.invoice_id:
                return {
                    "status": "blocked",
                    "detail": "Esta operación no es elegible para recuperación automática segura; requiere revisión.",
                }

            inv = item.invoice
            with transaction.atomic():
                locked_inv = SalesInvoice.objects.select_for_update().get(pk=inv.pk)
                existing_attempt = locked_inv.emission_attempts.order_by("-attempt_number").first()
                if existing_attempt is not None:
                    item.attempt_id = str(existing_attempt.pk)
                    item.status = ContingencyQueueItem.STATUS_PENDING_RECONCILIATION
                    item.next_retry_at = now
                    item.save(update_fields=["attempt_id", "status", "next_retry_at", "updated_at"])
                    return {"status": "reconciling", "attempt_id": str(existing_attempt.pk)}

                if locked_inv.fiscal_number or locked_inv.sent_at:
                    return {
                        "status": "blocked",
                        "detail": "La factura tiene indicios de envío previo; escalada a revisión.",
                    }

                prep = (
                    PrepModel.objects.filter(invoice=locked_inv, invoice_version=locked_inv.version)
                    .order_by("-created_at")
                    .first()
                )
                if prep is None:
                    from .preparation import prepare_invoice

                    locked_inv.status = SalesInvoice.STATUS_DRAFT
                    locked_inv.save(update_fields=["status", "updated_at"])
                    prep = prepare_invoice(locked_inv, actor=actor)
                    locked_inv.refresh_from_db()

                from .emission import start_emission

                attempt = start_emission(locked_inv, prep, actor=actor)
                meta = dict(item.metadata or {})
                meta["transmission_attempts"] = 0
                meta["resolution_status"] = "recovered_for_emission"
                item.metadata = meta
                item.attempt_id = str(attempt.pk)
                item.idempotency_key = str(attempt.document_uuid)
                item.retry_count = 0
                item.status = ContingencyQueueItem.STATUS_QUEUED
                item.last_error_code = ""
                item.last_error_message = ""
                item.next_retry_at = now
                cls._append_history(
                    item,
                    action="recover_operation",
                    outcome="attempt_created",
                    detail="Se recuperó el intento de emisión de forma segura y se programó su envío.",
                )
                item.save()

            res = DocumentRecoveryService.recover_item(item.id, force=True, actor=actor, worker_id=f"resolve:{getattr(actor, 'id', 'sys')}")
            AuditLog.objects.create(
                actor=actor,
                tenant=getattr(company, "tenant", None),
                action="contingency.smart_recover_operation",
                entity="ContingencyQueueItem",
                status="info",
                message=f"Recuperación segura ejecutada sobre documento -> {res.get('status')}",
                metadata={"queue_item_id": str(item.id), "result": res},
            )
            return res

        if action in ("check_status", "reconcile", "retry_now"):
            meta = dict(item.metadata or {})
            meta["reconciliation_checks"] = int(meta.get("reconciliation_checks", 0)) + 1
            item.metadata = meta
            cls._append_history(
                item,
                action="check_status",
                outcome="executed",
                detail="Consulta de estado ejecutada.",
            )
            item.save(update_fields=["metadata", "updated_at"])
            return DocumentRecoveryService.recover_item(
                item.id, force=True, actor=actor, worker_id=f"user:{getattr(actor, 'id', 'sys')}"
            )

        if action == "resume_processing":
            if diag["responsible"] in ("user", "admin") or diag["problem_code"] == "MISSING_EMISSION_ATTEMPT_UNCERTAIN":
                return {
                    "status": "blocked",
                    "detail": "Resuelve primero la novedad señalada antes de reanudar el procesamiento.",
                }
            meta = dict(item.metadata or {})
            meta["transmission_attempts"] = 0
            meta["resolution_status"] = "resumed"
            item.metadata = meta
            item.retry_count = 0
            item.status = ContingencyQueueItem.STATUS_QUEUED
            item.next_retry_at = now
            cls._append_history(
                item,
                action="resume_processing",
                outcome="resumed",
                detail="Procesamiento automático reanudado.",
            )
            item.save(update_fields=["metadata", "retry_count", "status", "next_retry_at", "updated_at"])
            return DocumentRecoveryService.recover_item(
                item.id, force=True, actor=actor, worker_id=f"resume:{getattr(actor, 'id', 'sys')}"
            )

        if action == "recover_documents":
            if item.invoice_id and item.invoice.status == SalesInvoice.STATUS_VALIDATED:
                from .tasks import recover_invoice_documents_task

                recover_invoice_documents_task.delay(str(item.invoice_id))
                cls._append_history(item, action="recover_documents", outcome="queued", detail="Recuperación documental encolada.")
                item.save(update_fields=["metadata", "updated_at"])
                return {"status": "queued", "detail": "Recuperación de PDF/XML iniciada."}
            return {"status": "blocked", "detail": "El documento aún no está validado para recuperar archivos."}

        if action == "retry_email":
            if item.invoice_id and item.invoice.status == SalesInvoice.STATUS_VALIDATED:
                from .tasks import send_invoice_email_task

                send_invoice_email_task.delay(str(item.invoice_id))
                cls._append_history(item, action="retry_email", outcome="queued", detail="Reintento de entrega por correo encolado.")
                item.save(update_fields=["metadata", "updated_at"])
                return {"status": "queued", "detail": "Envío de correo programado."}
            return {"status": "blocked", "detail": "El documento aún no está validado para enviarse."}

        if action == "request_support":
            with transaction.atomic():
                locked_item = ContingencyQueueItem.objects.select_for_update().get(pk=item.pk)
                existing = (
                    FiscalReviewRequest.objects.filter(queue_item=locked_item)
                    .exclude(status__in=[FiscalReviewRequest.STATUS_RESOLVED, FiscalReviewRequest.STATUS_CLOSED])
                    .order_by("-created_at")
                    .first()
                )
                if existing:
                    return {
                        "status": "already_exists",
                        "reference": existing.reference,
                        "detail": f"Ya existe una solicitud de revisión registrada ({existing.reference}).",
                    }

                from django.db.models import Max

                last_count = FiscalReviewRequest.objects.count() + 1
                ref = f"REV-{last_count:06d}"
                while FiscalReviewRequest.objects.filter(reference=ref).exists():
                    last_count += 1
                    ref = f"REV-{last_count:06d}"

                sanitized_snapshot = {
                    "problem_code": diag["problem_code"],
                    "problem_title": diag["problem_title"],
                    "explanation": diag["explanation"],
                    "evidence": diag["evidence"],
                    "last_error_code": locked_item.last_error_code,
                    "last_error_message": locked_item.last_error_message,
                }
                req = FiscalReviewRequest.objects.create(
                    reference=ref,
                    company=locked_item.company,
                    environment=locked_item.environment,
                    queue_item=locked_item,
                    document_kind=locked_item.document_kind,
                    invoice=locked_item.invoice,
                    note=locked_item.note,
                    problem_code=diag["problem_code"],
                    reason=diag["explanation"],
                    diagnostic_snapshot=sanitized_snapshot,
                    priority=(
                        FiscalReviewRequest.PRIORITY_URGENT
                        if locked_item.priority >= 100
                        else FiscalReviewRequest.PRIORITY_HIGH
                    ),
                    status=FiscalReviewRequest.STATUS_PENDING_ASSIGNMENT,
                    requested_by=actor,
                    history=[
                        {
                            "at": now.isoformat(),
                            "event": "created",
                            "by": getattr(actor, "email", "sistema"),
                            "detail": f"Solicitud {ref} registrada ({diag['problem_code']}).",
                        }
                    ],
                )

                meta = dict(locked_item.metadata or {})
                meta["support_requested"] = True
                meta["support_requested_at"] = now.isoformat()
                meta["support_reference"] = ref
                meta["resolution_status"] = "review_requested"
                locked_item.metadata = meta
                cls._append_history(
                    locked_item,
                    action="request_support",
                    outcome=ref,
                    detail=f"Solicitud de revisión {ref} registrada para seguimiento técnico.",
                )
                locked_item.save(update_fields=["metadata", "updated_at"])

            AuditLog.objects.create(
                actor=actor,
                tenant=getattr(company, "tenant", None),
                action="contingency.support_requested",
                entity="FiscalReviewRequest",
                status="warning",
                message=f"Solicitud de revisión {ref} creada para {item.get_document_kind_display()} ({diag['problem_code']}).",
                metadata={"queue_item_id": str(item.id), "review_reference": ref, "problem_code": diag["problem_code"]},
            )
            return {
                "status": "created",
                "reference": ref,
                "detail": (
                    f"Solicitud de revisión registrada correctamente. Referencia: {ref}. "
                    "Nuestro equipo técnico dispone de la información necesaria para revisar este documento."
                ),
            }

        return {"status": "unsupported", "detail": "Acción no soportada."}
