from __future__ import annotations

import hashlib
import hmac
import json
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.audit.models import AuditLog
from apps.companies.models import CompanyProviderLink
from apps.dian.matias_service import decrypt_secret, encrypt_secret, get_connection, matias_request
from apps.dian.views import IsSuperAdmin
from apps.tenants.portal_access import resolve_portal_company

from .contingency_classifier import MATIAS_CONTINGENCY_CAPABILITIES
from .contingency_monitor import FiscalHealthMonitor
from .contingency_queue import (
    AutomaticTransmissionQueue,
    ContingencyEngine,
    get_company_contingency_config,
)
from .smart_resolution import SmartResolutionService
from .models import (
    ContingencyAutomationConfig,
    ContingencyIncident,
    ContingencyQueueItem,
    ElectronicNote,
    FiscalReviewRequest,
    FiscalServiceState,
    InvoiceEmissionAttempt,
    MatiasWebhookEvent,
    MatiasWebhookSubscription,
    PaperContingencyInvoice,
    SalesInvoice,
    SalesInvoiceLine,
    SalesInvoicePayment,
)


def _serialize_incident(inc: ContingencyIncident) -> dict:
    return {
        "id": str(inc.id),
        "scope": "company" if inc.company_id else "global",
        "company_id": str(inc.company_id) if inc.company_id else None,
        "environment": inc.environment,
        "service": inc.service,
        "service_label": inc.get_service_display(),
        "incident_type": inc.incident_type,
        "incident_type_label": inc.get_incident_type_display(),
        "status": inc.status,
        "status_label": inc.get_status_display(),
        "title": inc.title,
        "reason": inc.reason,
        "started_at": inc.started_at.isoformat() if inc.started_at else None,
        "resolved_at": inc.resolved_at.isoformat() if inc.resolved_at else None,
        "total_documents_queued": inc.total_documents_queued,
        "total_documents_recovered": inc.total_documents_recovered,
        "evidence": inc.evidence or {},
    }


def _can_safely_cancel(item: ContingencyQueueItem, doc_status: str) -> bool:
    if item.status != ContingencyQueueItem.STATUS_QUEUED:
        return False
    if doc_status not in ("draft", "prepared", ""):
        return False
    if item.invoice_id:
        has_remote = InvoiceEmissionAttempt.objects.filter(
            invoice_id=item.invoice_id
        ).exclude(matias_uuid="").exists()
        if has_remote:
            return False
    return True


def _commercial_mapping(item: ContingencyQueueItem, doc_status: str) -> tuple[str, str, str]:
    if item.status == ContingencyQueueItem.STATUS_REGULARIZED or doc_status == SalesInvoice.STATUS_VALIDATED:
        return (
            "regularized",
            "Regularizada",
            "El documento fue validado correctamente y quedó registrado con su estado fiscal definitivo.",
        )
    if item.status == ContingencyQueueItem.STATUS_REQUIRES_ATTENTION:
        return (
            "requires_attention",
            "Requiere atención",
            "Se presentó una novedad que requiere revisión antes de completar la emisión electrónica.",
        )
    if item.status == ContingencyQueueItem.STATUS_PENDING_RECONCILIATION:
        return (
            "verifying",
            "Verificando",
            "El documento está guardado de forma segura. NUVVI está consultando automáticamente su estado.",
        )
    if item.status in (ContingencyQueueItem.STATUS_PROCESSING, ContingencyQueueItem.STATUS_RETRYING):
        return (
            "processing",
            "Procesando",
            "NUVVI está gestionando automáticamente la transmisión y validación del documento.",
        )
    if (item.metadata or {}).get("contingency_type") == "03":
        return (
            "contingency",
            "En contingencia",
            "Documento expedido bajo modalidad de contingencia autorizada. NUVVI completará su regularización.",
        )
    return (
        "pending_emission",
        "Pendiente de emisión",
        "La operación está guardada de forma segura y NUVVI la transmitirá automáticamente en cuanto el servicio esté disponible.",
    )


def _serialize_queue_item(item: ContingencyQueueItem, *, include_technical: bool = False) -> dict:
    doc_number = "Pendiente"
    customer_name = ""
    total = "0.00"
    doc_status = ""
    has_fiscal_number = False
    if item.invoice_id and item.invoice:
        has_fiscal_number = bool(item.invoice.fiscal_number)
        doc_number = item.invoice.fiscal_number or "Pendiente"
        customer_name = item.invoice.customer_name or ""
        total = str(item.invoice.total)
        doc_status = item.invoice.status
    elif item.note_id and item.note:
        has_fiscal_number = bool(item.note.full_number)
        doc_number = item.note.full_number or "Pendiente"
        customer_name = item.note.customer_name or ""
        total = str(item.note.total)
        doc_status = item.note.status

    comm_status, comm_label, comm_explanation = _commercial_mapping(item, doc_status)
    can_cancel = _can_safely_cancel(item, doc_status)
    diagnosis = SmartResolutionService.diagnose(item, include_technical=include_technical)
    timeline = SmartResolutionService.build_real_timeline(item)

    payload = {
        "id": str(item.id),
        "document_kind": item.document_kind,
        "document_kind_label": item.get_document_kind_display(),
        "document_id": str(item.invoice_id or item.note_id or ""),
        "document_number": doc_number,
        "has_fiscal_number": has_fiscal_number,
        "customer_name": customer_name,
        "total": total,
        "document_status": doc_status,
        "environment": item.environment,
        "status": item.status,
        "status_label": item.get_status_display(),
        "commercial_status": comm_status,
        "commercial_status_label": comm_label,
        "commercial_explanation": diagnosis.get("explanation") or comm_explanation,
        "can_cancel": can_cancel,
        "diagnosis": diagnosis,
        "timeline": timeline,
        "is_legal_electronic_invoice": doc_status == SalesInvoice.STATUS_VALIDATED,
        "last_checked_at": item.last_checked_at.isoformat() if item.last_checked_at else None,
        "regularized_at": item.regularized_at.isoformat() if item.regularized_at else None,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }
    if include_technical and "technical_details" in diagnosis:
        payload["technical_details"] = {
            **diagnosis["technical_details"],
            "priority": item.priority,
            "failure_category": item.failure_category,
            "last_error_code": item.last_error_code,
            "last_error_message": item.last_error_message,
            "retry_count": diagnosis["technical_details"]["transmission_attempts"],
            "max_retries": diagnosis["technical_details"]["max_transmission_attempts"],
            "deadline_at": item.deadline_at.isoformat() if item.deadline_at else None,
            "deadline_basis": (item.metadata or {}).get("deadline_basis", "facturador_48h"),
            "incident_id": str(item.incident_id) if item.incident_id else None,
        }
    return payload


def _serialize_paper_invoice(paper: PaperContingencyInvoice) -> dict:
    return {
        "id": str(paper.id),
        "environment": paper.environment,
        "contingency_prefix": paper.contingency_prefix,
        "contingency_number": paper.contingency_number,
        "issued_at": paper.issued_at.isoformat() if paper.issued_at else None,
        "reason": paper.reason,
        "customer_name": paper.customer_name,
        "customer_document": paper.customer_document,
        "subtotal": str(paper.subtotal),
        "tax_amount": str(paper.tax_amount),
        "total": str(paper.total),
        "currency": paper.currency,
        "status": paper.status,
        "status_label": paper.get_status_display(),
        "electronic_invoice_id": str(paper.electronic_invoice_id) if paper.electronic_invoice_id else None,
        "electronic_invoice_number": (
            paper.electronic_invoice.fiscal_number if paper.electronic_invoice_id and paper.electronic_invoice else None
        ),
        "notes": paper.notes,
        "created_at": paper.created_at.isoformat() if paper.created_at else None,
    }


def _serialize_config(cfg: ContingencyAutomationConfig) -> dict:
    return {
        "auto_queue_enabled": cfg.auto_queue_enabled,
        "auto_reconcile_enabled": cfg.auto_reconcile_enabled,
        "auto_transmit_on_recovery": cfg.auto_transmit_on_recovery,
        "queue_paused": cfg.queue_paused,
        "notify_on_outage": cfg.notify_on_outage,
        "notify_on_recovery": cfg.notify_on_recovery,
        "notify_on_attention": cfg.notify_on_attention,
        "notification_emails": cfg.notification_emails or [],
        "max_auto_retries": cfg.max_auto_retries,
        "updated_at": cfg.updated_at.isoformat() if cfg.updated_at else None,
    }


class MatiasWebhookView(APIView):
    """Receives MATIAS webhooks with HMAC-SHA256 verification on raw bytes and X-Webhook-Id deduplication."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request, subscription_id=None):
        raw_body = request.body or b""
        provided_sig = (request.headers.get("X-Webhook-Signature") or "").strip()
        if provided_sig.lower().startswith("sha256="):
            provided_sig = provided_sig.split("=", 1)[1].strip()

        matched_sub = None
        candidates: list[tuple[MatiasWebhookSubscription | None, str]] = []

        if subscription_id is not None:
            sub = MatiasWebhookSubscription.objects.select_related("company").filter(
                pk=subscription_id, active=True
            ).first()
            if not sub or not sub.encrypted_secret:
                return Response(
                    {"detail": "Suscripción de webhook no encontrada o inactiva.", "code": "webhook_secret_not_configured"},
                    status=status.HTTP_403_FORBIDDEN,
                )
            try:
                candidates.append((sub, decrypt_secret(sub.encrypted_secret)))
            except Exception:
                return Response(
                    {"detail": "No se pudo validar el secreto del webhook.", "code": "webhook_secret_not_configured"},
                    status=status.HTTP_403_FORBIDDEN,
                )
        else:
            for sub in MatiasWebhookSubscription.objects.select_related("company").filter(active=True).exclude(encrypted_secret=""):
                try:
                    candidates.append((sub, decrypt_secret(sub.encrypted_secret)))
                except Exception:
                    continue
            global_secret = (getattr(settings, "MATIAS_WEBHOOK_SECRET", "") or "").strip()
            if global_secret:
                candidates.append((None, global_secret))

        if not candidates:
            return Response(
                {"detail": "Webhook secret no configurado.", "code": "webhook_secret_not_configured"},
                status=status.HTTP_403_FORBIDDEN,
            )

        sig_valid = False
        for sub_obj, secret in candidates:
            expected_sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
            if bool(provided_sig) and hmac.compare_digest(expected_sig.lower(), provided_sig.lower()):
                sig_valid = True
                matched_sub = sub_obj
                break

        if not sig_valid:
            return Response(
                {"detail": "Firma de webhook inválida.", "code": "invalid_webhook_signature"},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        try:
            payload = json.loads(raw_body.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            return Response({"detail": "JSON inválido."}, status=status.HTTP_400_BAD_REQUEST)

        header_event_id = (request.headers.get("X-Webhook-Id") or "").strip()
        body_event_id = str(payload.get("id") or "").strip()
        if header_event_id and body_event_id and header_event_id != body_event_id:
            return Response(
                {"detail": "X-Webhook-Id no coincide con payload.id.", "code": "webhook_id_mismatch"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        event_id = header_event_id or body_event_id or hashlib.sha256(raw_body).hexdigest()
        event_type = (
            (request.headers.get("X-Webhook-Event") or "").strip()
            or str(payload.get("type") or "").strip()
        )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        doc_uuid = str(data.get("uuid") or data.get("document_uuid") or "").strip()

        safe_headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower().startswith("x-webhook-")
        }

        with transaction.atomic():
            event, created = MatiasWebhookEvent.objects.get_or_create(
                event_id=event_id[:120],
                defaults={
                    "event_type": event_type[:80],
                    "company": matched_sub.company if matched_sub and matched_sub.company_id else None,
                    "environment": matched_sub.environment if matched_sub else "sandbox",
                    "document_uuid": doc_uuid[:80],
                    "signature_valid": True,
                    "payload": payload,
                    "headers": safe_headers,
                    "processing_status": MatiasWebhookEvent.STATUS_RECEIVED,
                },
            )
            if not created and event.processing_status in (
                MatiasWebhookEvent.STATUS_RECEIVED,
                MatiasWebhookEvent.STATUS_PROCESSED,
            ):
                return Response({"ok": True, "duplicate": True, "event_id": event.event_id})

        from .tasks import process_matias_webhook_event_task

        if getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
            self._process_webhook_event(event, event_type, doc_uuid, data, matched_sub=matched_sub)
        else:
            process_matias_webhook_event_task.delay(str(event.id))
        return Response({"ok": True, "duplicate": False, "event_id": event.event_id})

    @staticmethod
    def _process_webhook_event(
        event: MatiasWebhookEvent,
        event_type: str,
        doc_uuid: str,
        data: dict,
        *,
        matched_sub: MatiasWebhookSubscription | None = None,
    ) -> None:
        from .emission import reconcile_attempt
        from .notes_emission import reconcile_note_attempt

        now = timezone.now()
        try:
            invoice = None
            note = None
            if doc_uuid:
                inv_qs = InvoiceEmissionAttempt.objects.select_related("invoice", "invoice__company").filter(
                    matias_uuid=doc_uuid
                )
                if matched_sub:
                    inv_qs = inv_qs.filter(environment=matched_sub.environment)
                    if matched_sub.company_id:
                        inv_qs = inv_qs.filter(company_id=matched_sub.company_id)
                elif event.environment:
                    inv_qs = inv_qs.filter(environment=event.environment)
                inv_attempt = inv_qs.order_by("-attempt_number").first()
                if inv_attempt:
                    invoice = inv_attempt.invoice
                else:
                    note_qs = ElectronicNote.objects.select_related("company").filter(matias_uuid=doc_uuid)
                    if matched_sub:
                        note_qs = note_qs.filter(environment=matched_sub.environment)
                        if matched_sub.company_id:
                            note_qs = note_qs.filter(company_id=matched_sub.company_id)
                    elif event.environment:
                        note_qs = note_qs.filter(environment=event.environment)
                    note = note_qs.first()

            target_company = invoice.company if invoice else (note.company if note else None)
            if target_company:
                event.company = target_company
                event.environment = target_company.environment

            if event_type in ("document.accepted", "document.rejected", "document.emitted"):
                if invoice and invoice.status != SalesInvoice.STATUS_VALIDATED:
                    attempt = invoice.emission_attempts.order_by("-attempt_number").first()
                    if attempt:
                        reconcile_attempt(attempt.pk)
                        invoice.refresh_from_db()
                    if invoice.status == SalesInvoice.STATUS_VALIDATED:
                        ContingencyEngine.mark_regularized_for_document(invoice=invoice)
                        FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_DIAN, invoice.company.environment)
                elif note and note.status != ElectronicNote.STATUS_VALIDATED:
                    attempt = note.emission_attempts.order_by("-attempt_number").first()
                    if attempt:
                        reconcile_note_attempt(attempt.pk)
                        note.refresh_from_db()
                    if note.status == ElectronicNote.STATUS_VALIDATED:
                        ContingencyEngine.mark_regularized_for_document(note=note)
                        FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_DIAN, note.company.environment)

                event.processing_status = MatiasWebhookEvent.STATUS_PROCESSED
            elif event_type.startswith("email.") or event_type == "bulk.batch.completed":
                event.processing_status = MatiasWebhookEvent.STATUS_PROCESSED
            else:
                event.processing_status = MatiasWebhookEvent.STATUS_IGNORED

            event.processed_at = now
            event.save(update_fields=["company", "environment", "processing_status", "processed_at"])
        except Exception as exc:
            event.processing_status = MatiasWebhookEvent.STATUS_FAILED
            event.error_message = str(exc)[:1000]
            event.processed_at = now
            event.save(update_fields=["processing_status", "error_message", "processed_at"])


class ContingencyOverviewView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _member, _role = resolve_portal_company(request)
        env = company.environment
        config = get_company_contingency_config(company)
        health = FiscalHealthMonitor.get_status_summary(env, company=company)

        queue_qs = ContingencyQueueItem.objects.filter(company=company, environment=env).select_related("invoice", "note")
        status_filter = (request.query_params.get("status") or "").strip()
        kind_filter = (request.query_params.get("document_kind") or "").strip()

        counts = queue_qs.aggregate(
            pending=Count(
                "id",
                filter=Q(
                    status__in=[
                        ContingencyQueueItem.STATUS_PENDING_RECONCILIATION,
                        ContingencyQueueItem.STATUS_QUEUED,
                    ]
                ),
            ),
            processing=Count(
                "id",
                filter=Q(
                    status__in=[
                        ContingencyQueueItem.STATUS_PROCESSING,
                        ContingencyQueueItem.STATUS_RETRYING,
                    ]
                ),
            ),
            attention=Count("id", filter=Q(status=ContingencyQueueItem.STATUS_REQUIRES_ATTENTION)),
            regularized=Count("id", filter=Q(status=ContingencyQueueItem.STATUS_REGULARIZED)),
        )

        filtered_queue = queue_qs
        if status_filter:
            filtered_queue = filtered_queue.filter(status=status_filter)
        if kind_filter:
            filtered_queue = filtered_queue.filter(document_kind=kind_filter)

        is_admin = bool(request.user.is_staff or request.user.is_superuser or _role in ("owner", "admin"))
        incidents_qs = (
            ContingencyIncident.objects.filter(environment=env)
            .filter(Q(company=company) | Q(company__isnull=True))
            .order_by("-started_at")[:40]
        )
        paper_qs = PaperContingencyInvoice.objects.filter(company=company, environment=env).select_related(
            "electronic_invoice"
        )[:50]

        return Response(
            {
                "health": health,
                "capabilities": MATIAS_CONTINGENCY_CAPABILITIES,
                "config": _serialize_config(config),
                "is_admin": is_admin,
                "kpis": {
                    "pending_count": counts["pending"] or 0,
                    "processing_count": counts["processing"] or 0,
                    "regularized_count": counts["regularized"] or 0,
                    "attention_count": counts["attention"] or 0,
                    "active_incidents_count": health["active_incidents_count"],
                    "paper_invoices_count": PaperContingencyInvoice.objects.filter(
                        company=company, environment=env
                    ).count(),
                },
                "queue_items": [_serialize_queue_item(it, include_technical=is_admin) for it in filtered_queue[:100]],
                "incidents": [_serialize_incident(inc) for inc in incidents_qs],
                "paper_invoices": [_serialize_paper_invoice(p) for p in paper_qs],
            }
        )


class ContingencyQueueItemActionView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        company, _member, _role = resolve_portal_company(request)
        item = ContingencyQueueItem.objects.filter(pk=pk, company=company, environment=company.environment).first()
        if not item:
            return Response({"detail": "Elemento de contingencia no encontrado."}, status=status.HTTP_404_NOT_FOUND)

        action = (request.data.get("action") or "").strip()
        is_admin = bool(request.user.is_staff or request.user.is_superuser or _role in ("owner", "admin"))
        if action in (
            "run_diagnostic",
            "recover_operation",
            "check_status",
            "reconcile",
            "retry_now",
            "resume_processing",
            "recover_documents",
            "retry_email",
            "request_support",
        ):
            res = SmartResolutionService.execute_action(item, action, actor=request.user, company=company)
            item.refresh_from_db()
            return Response({"result": res, "item": _serialize_queue_item(item, include_technical=is_admin)})

        if action == "cancel":
            if item.status == ContingencyQueueItem.STATUS_REGULARIZED:
                return Response({"detail": "El documento ya fue regularizado."}, status=status.HTTP_400_BAD_REQUEST)
            doc_status = item.invoice.status if item.invoice_id and item.invoice else (
                item.note.status if item.note_id and item.note else ""
            )
            if not _can_safely_cancel(item, doc_status):
                return Response(
                    {
                        "detail": "No se puede cancelar una operación ya transmitida o cuyo resultado fiscal está en verificación.",
                        "code": "unsafe_cancellation_blocked",
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            item.status = ContingencyQueueItem.STATUS_CANCELLED
            item.locked_by = ""
            item.locked_at = None
            item.save(update_fields=["status", "locked_by", "locked_at", "updated_at"])
            return Response({"result": {"status": "cancelled"}, "item": _serialize_queue_item(item)})

        return Response({"detail": "Acción no soportada."}, status=status.HTTP_400_BAD_REQUEST)


class ContingencyProcessQueueView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _member, _role = resolve_portal_company(request)
        stats = AutomaticTransmissionQueue.process_due_items(
            batch_size=20,
            company=company,
            environment=company.environment,
            worker_id=f"manual:{request.user.id}",
        )
        return Response({"stats": stats})


class ContingencyConfigView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request):
        company, _member, _role = resolve_portal_company(request)
        config = get_company_contingency_config(company)
        bool_fields = (
            "auto_queue_enabled",
            "auto_reconcile_enabled",
            "auto_transmit_on_recovery",
            "queue_paused",
            "notify_on_outage",
            "notify_on_recovery",
            "notify_on_attention",
        )
        for field in bool_fields:
            if field in request.data:
                setattr(config, field, bool(request.data[field]))

        if "notification_emails" in request.data and isinstance(request.data["notification_emails"], list):
            config.notification_emails = [
                str(e).strip().lower() for e in request.data["notification_emails"] if str(e).strip()
            ][:10]

        if "max_auto_retries" in request.data:
            try:
                val = int(request.data["max_auto_retries"])
                config.max_auto_retries = max(1, min(30, val))
            except (TypeError, ValueError):
                return Response({"detail": "max_auto_retries inválido."}, status=status.HTTP_400_BAD_REQUEST)

        config.updated_by = request.user
        config.save()
        return Response({"config": _serialize_config(config)})


class ContingencyIncidentView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _member, _role = resolve_portal_company(request)
        incident_type = (request.data.get("incident_type") or ContingencyIncident.TYPE_MANUAL_PAPER).strip()
        if incident_type not in dict(ContingencyIncident.TYPE_CHOICES):
            return Response({"detail": "Tipo de incidencia inválido."}, status=status.HTTP_400_BAD_REQUEST)

        title = (request.data.get("title") or "Incidencia reportada manualmente").strip()[:180]
        reason = (request.data.get("reason") or "").strip()
        if not reason:
            return Response({"detail": "Debes indicar el motivo de la incidencia."}, status=status.HTTP_400_BAD_REQUEST)

        incident = ContingencyIncident.objects.create(
            company=company,
            environment=company.environment,
            service=FiscalServiceState.SERVICE_DIAN,
            incident_type=incident_type,
            status=ContingencyIncident.STATUS_ACTIVE,
            title=title,
            reason=reason,
            declared_by=request.user,
            evidence={"manual": True},
        )
        return Response({"incident": _serialize_incident(incident)}, status=status.HTTP_201_CREATED)


class ContingencyIncidentResolveView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        company, _member, _role = resolve_portal_company(request)
        incident = ContingencyIncident.objects.filter(pk=pk, company=company, environment=company.environment).first()
        if not incident:
            return Response(
                {"detail": "Incidencia de empresa no encontrada (las incidencias globales se resuelven automáticamente)."},
                status=status.HTTP_404_NOT_FOUND,
            )
        incident.status = ContingencyIncident.STATUS_RESOLVED
        incident.resolved_at = timezone.now()
        incident.resolved_by = request.user
        incident.save(update_fields=["status", "resolved_at", "resolved_by"])
        return Response({"incident": _serialize_incident(incident)})


class PaperContingencyInvoiceView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _member, _role = resolve_portal_company(request)
        qs = PaperContingencyInvoice.objects.filter(company=company, environment=company.environment).select_related(
            "electronic_invoice"
        )
        return Response({"results": [_serialize_paper_invoice(p) for p in qs[:100]]})

    def post(self, request):
        company, _member, _role = resolve_portal_company(request)
        prefix = (request.data.get("contingency_prefix") or "").strip()[:16]
        number = (request.data.get("contingency_number") or "").strip()[:40]
        reason = (request.data.get("reason") or "").strip()[:255]
        customer_name = (request.data.get("customer_name") or "").strip()[:200]
        customer_document = (request.data.get("customer_document") or "").strip()[:40]
        issued_at_raw = (request.data.get("issued_at") or "").strip()

        if not number or not reason or not customer_name:
            return Response(
                {"detail": "Número, motivo y nombre del adquirente son obligatorios."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        issued_at = parse_datetime(issued_at_raw) if issued_at_raw else timezone.now()
        if issued_at is None:
            return Response({"detail": "Fecha de expedición inválida."}, status=status.HTTP_400_BAD_REQUEST)
        if timezone.is_naive(issued_at):
            issued_at = timezone.make_aware(issued_at, timezone.get_current_timezone())

        try:
            subtotal = Decimal(str(request.data.get("subtotal") or "0"))
            tax_amount = Decimal(str(request.data.get("tax_amount") or "0"))
            total = Decimal(str(request.data.get("total") or (subtotal + tax_amount)))
        except (InvalidOperation, TypeError):
            return Response({"detail": "Valores monetarios inválidos."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                paper = PaperContingencyInvoice.objects.create(
                    company=company,
                    environment=company.environment,
                    contingency_prefix=prefix,
                    contingency_number=number,
                    issued_at=issued_at,
                    reason=reason,
                    customer_name=customer_name,
                    customer_document=customer_document,
                    subtotal=subtotal,
                    tax_amount=tax_amount,
                    total=total,
                    notes=(request.data.get("notes") or "").strip(),
                    created_by=request.user,
                )
        except IntegrityError:
            return Response(
                {"detail": "Ya existe una factura de contingencia en papel con ese prefijo y número."},
                status=status.HTTP_409_CONFLICT,
            )

        return Response({"paper_invoice": _serialize_paper_invoice(paper)}, status=status.HTTP_201_CREATED)


class AdminContingencyOverviewView(APIView):
    permission_classes = [IsAuthenticated, IsSuperAdmin]

    def get(self, request):
        sandbox = FiscalHealthMonitor.get_status_summary("sandbox")
        production = FiscalHealthMonitor.get_status_summary("production")
        active_incidents = ContingencyIncident.objects.filter(
            status__in=[ContingencyIncident.STATUS_ACTIVE, ContingencyIncident.STATUS_RECOVERING]
        ).order_by("-started_at")[:25]
        queue_summary = ContingencyQueueItem.objects.aggregate(
            pending=Count(
                "id",
                filter=Q(
                    status__in=[
                        ContingencyQueueItem.STATUS_PENDING_RECONCILIATION,
                        ContingencyQueueItem.STATUS_QUEUED,
                        ContingencyQueueItem.STATUS_RETRYING,
                        ContingencyQueueItem.STATUS_PROCESSING,
                    ]
                ),
            ),
            attention=Count("id", filter=Q(status=ContingencyQueueItem.STATUS_REQUIRES_ATTENTION)),
            regularized=Count("id", filter=Q(status=ContingencyQueueItem.STATUS_REGULARIZED)),
        )
        recent_webhooks = MatiasWebhookEvent.objects.order_by("-received_at")[:15]

        return Response(
            {
                "environments": {"sandbox": sandbox, "production": production},
                "capabilities": MATIAS_CONTINGENCY_CAPABILITIES,
                "queue_summary": {
                    "pending": queue_summary["pending"] or 0,
                    "attention": queue_summary["attention"] or 0,
                    "regularized": queue_summary["regularized"] or 0,
                },
                "active_incidents": [_serialize_incident(inc) for inc in active_incidents],
                "recent_webhooks": [
                    {
                        "id": str(w.id),
                        "event_id": w.event_id,
                        "event_type": w.event_type,
                        "document_uuid": w.document_uuid,
                        "processing_status": w.processing_status,
                        "received_at": w.received_at.isoformat() if w.received_at else None,
                    }
                    for w in recent_webhooks
                ],
            }
        )


def _serialize_webhook_sub(sub: MatiasWebhookSubscription) -> dict:
    return {
        "id": str(sub.id),
        "environment": sub.environment,
        "matias_webhook_id": sub.matias_webhook_id,
        "name": sub.name,
        "callback_url": sub.callback_url,
        "events": sub.events or [],
        "has_secret": bool(sub.encrypted_secret),
        "active": sub.active,
        "last_tested_at": sub.last_tested_at.isoformat() if sub.last_tested_at else None,
        "last_test_status": sub.last_test_status,
        "created_at": sub.created_at.isoformat() if sub.created_at else None,
    }


class MatiasWebhookSubscriptionView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _member, _role = resolve_portal_company(request)
        subs = MatiasWebhookSubscription.objects.filter(
            company=company, environment=company.environment
        )
        return Response({"results": [_serialize_webhook_sub(s) for s in subs]})

    def post(self, request):
        company, _member, _role = resolve_portal_company(request)
        name = (request.data.get("name") or f"Webhook {company.legal_name}").strip()[:120]
        callback_url = (request.data.get("callback_url") or "").strip()[:500]
        events = request.data.get("events") if isinstance(request.data.get("events"), list) else [
            "document.accepted",
            "document.rejected",
            "document.emitted",
        ]
        raw_secret = (request.data.get("secret") or "").strip()
        matias_webhook_id = (request.data.get("matias_webhook_id") or "").strip()[:120]

        conn = get_connection(company.environment)
        if conn and conn.enabled and callback_url and not matias_webhook_id:
            try:
                from apps.companies.models import CompanyProviderLink
                from apps.dian.encryption import decrypt_secret
                from apps.dian.matias_service import matias_request

                link = CompanyProviderLink.objects.filter(
                    company=company, environment=company.environment, provider="matias"
                ).first()
                if link and link.matias_client_uuid and conn.encrypted_access_token:
                    token = decrypt_secret(conn.encrypted_access_token)
                    reg_res = matias_request(
                        conn,
                        f"/webhooks?client_uuid={link.matias_client_uuid}",
                        method="POST",
                        token=token,
                        payload={"name": name, "url": callback_url, "events": events},
                        timeout=15,
                    )
                    if reg_res.get("ok") and isinstance(reg_res.get("data"), dict):
                        reg_data = reg_res["data"].get("data") or reg_res["data"]
                        if isinstance(reg_data, dict):
                            matias_webhook_id = str(reg_data.get("id") or matias_webhook_id)[:120]
                            raw_secret = str(reg_data.get("secret") or raw_secret).strip()
            except Exception:
                pass
        sub = MatiasWebhookSubscription.objects.create(
            company=company,
            connection=conn,
            environment=company.environment,
            matias_webhook_id=matias_webhook_id,
            name=name,
            callback_url=callback_url,
            events=events,
            encrypted_secret=encrypt_secret(raw_secret) if raw_secret else "",
            active=True,
            created_by=request.user,
        )
        return Response({"webhook": _serialize_webhook_sub(sub)}, status=status.HTTP_201_CREATED)


class MatiasWebhookTestView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        company, _member, _role = resolve_portal_company(request)
        sub = MatiasWebhookSubscription.objects.filter(
            pk=pk, company=company, environment=company.environment
        ).first()
        if not sub:
            return Response({"detail": "Suscripción de webhook no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        if not sub.matias_webhook_id:
            return Response(
                {"detail": "La suscripción no tiene matias_webhook_id asociado."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        conn = sub.connection or get_connection(company.environment)
        if not conn or not conn.encrypted_access_token:
            return Response(
                {"detail": "No hay conexión MATIAS activa para este ambiente."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        link = CompanyProviderLink.objects.filter(company=company, environment=company.environment).first()
        query = f"?client_uuid={link.matias_client_uuid}" if link and link.matias_client_uuid else ""
        token = decrypt_secret(conn.encrypted_access_token)
        res = matias_request(
            conn,
            f"/webhooks/{sub.matias_webhook_id}/test{query}",
            method="POST",
            token=token,
            payload={},
            timeout=15,
        )
        sub.last_tested_at = timezone.now()
        sub.last_test_status = "ok" if res.get("ok") else f"http_{res.get('status_code') or 0}"
        sub.last_test_response = {"ok": bool(res.get("ok")), "status_code": res.get("status_code")}
        sub.save(update_fields=["last_tested_at", "last_test_status", "last_test_response", "updated_at"])
        return Response({"webhook": _serialize_webhook_sub(sub), "test_result": sub.last_test_response})


class PaperContingencyRegularizeView(APIView):
    """Links/transcribes a physical Type 03 contingency invoice to an electronic SalesInvoice without double-deducting stock."""

    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        company, _member, _role = resolve_portal_company(request)
        with transaction.atomic():
            paper = (
                PaperContingencyInvoice.objects.select_for_update()
                .filter(pk=pk, company=company, environment=company.environment)
                .first()
            )
            if not paper:
                return Response({"detail": "Factura de contingencia en papel no encontrada."}, status=status.HTTP_404_NOT_FOUND)
            if paper.electronic_invoice_id:
                return Response({"paper_invoice": _serialize_paper_invoice(paper), "already_linked": True})

            invoice = SalesInvoice.objects.create(
                company=company,
                customer=paper.customer,
                customer_name=paper.customer_name,
                customer_dni=paper.customer_document or "222222222222",
                customer_snapshot={
                    "contingency_type": "03",
                    "paper_invoice_id": str(paper.id),
                    "contingency_prefix": paper.contingency_prefix,
                    "contingency_number": paper.contingency_number,
                    "original_issued_at": paper.issued_at.isoformat() if paper.issued_at else None,
                    "skip_inventory_deduction": True,
                },
                environment=company.environment,
                status=SalesInvoice.STATUS_PREPARED,
                notes=(
                    f"Transcripción contingencia Tipo 03 · {paper.contingency_prefix}{paper.contingency_number} · "
                    f"Motivo: {paper.reason}"
                ),
                subtotal_gross=paper.subtotal,
                subtotal_net=paper.subtotal,
                tax_total=paper.tax_amount,
                total=paper.total,
                currency=paper.currency,
                created_by=request.user,
            )
            SalesInvoiceLine.objects.create(
                invoice=invoice,
                position=1,
                product_name=f"Regularización contingencia Tipo 03 ({paper.contingency_prefix}{paper.contingency_number})",
                description=paper.reason or "Transcripción factura contingencia en papel",
                quantity=Decimal("1.000"),
                unit_price=paper.subtotal,
                net_unit_price=paper.subtotal,
                gross_amount=paper.subtotal,
                discount_amount=Decimal("0.00"),
                net_amount=paper.subtotal,
                tax_amount=paper.tax_amount,
                total=paper.total,
            )
            SalesInvoicePayment.objects.create(
                invoice=invoice,
                payment_method_id=1,
                means_payment_id=10,
                value_paid=paper.total,
            )
            paper.electronic_invoice = invoice
            paper.status = PaperContingencyInvoice.STATUS_LINKED
            paper.metadata = {**(paper.metadata or {}), "skip_inventory_deduction": True}
            paper.save(update_fields=["electronic_invoice", "status", "metadata", "updated_at"])

            AuditLog.objects.create(
                actor=request.user,
                tenant=company.tenant,
                action="contingency.paper_type03_regularized",
                entity="PaperContingencyInvoice",
                status="info",
                message=f"Talonario Tipo 03 {paper.contingency_prefix}{paper.contingency_number} vinculado para transmisión.",
                metadata={"paper_invoice_id": str(paper.id), "sales_invoice_id": str(invoice.id)},
            )

        return Response({"paper_invoice": _serialize_paper_invoice(paper), "electronic_invoice_id": str(invoice.id)})


def _serialize_review_request(req: FiscalReviewRequest) -> dict:
    doc_number = "Pendiente"
    if req.invoice_id and req.invoice:
        doc_number = req.invoice.fiscal_number or "Pendiente"
    elif req.note_id and req.note:
        doc_number = req.note.full_number or "Pendiente"
    elif getattr(req, "radian_document_id", None) and req.radian_document:
        doc_number = req.radian_document.folio or req.radian_document.cufe_cude[:16]

    return {
        "id": str(req.id),
        "reference": req.reference,
        "company_id": str(req.company_id),
        "company_name": req.company.legal_name if req.company_id and req.company else "",
        "environment": req.environment,
        "queue_item_id": str(req.queue_item_id) if req.queue_item_id else None,
        "document_kind": req.document_kind,
        "document_kind_label": req.get_document_kind_display(),
        "document_number": doc_number,
        "problem_code": req.problem_code,
        "reason": req.reason,
        "diagnostic_snapshot": req.diagnostic_snapshot or {},
        "priority": req.priority,
        "priority_label": req.get_priority_display(),
        "status": req.status,
        "status_label": req.get_status_display(),
        "requested_by_email": req.requested_by.email if req.requested_by_id else None,
        "assigned_to_name": (
            req.assigned_to.full_name or req.assigned_to.email if req.assigned_to_id else None
        ),
        "resolution_notes": req.resolution_notes,
        "resolution_outcome": req.resolution_outcome,
        "history": req.history or [],
        "created_at": req.created_at.isoformat() if req.created_at else None,
        "resolved_at": req.resolved_at.isoformat() if req.resolved_at else None,
    }


class AdminFiscalReviewListView(APIView):
    permission_classes = [IsAuthenticated, IsSuperAdmin]

    def get(self, request):
        status_filter = (request.query_params.get("status") or "").strip()
        qs = FiscalReviewRequest.objects.select_related(
            "company", "invoice", "note", "requested_by", "assigned_to"
        )
        if status_filter:
            qs = qs.filter(status=status_filter)
        return Response({"results": [_serialize_review_request(r) for r in qs[:100]]})


class AdminFiscalReviewActionView(APIView):
    permission_classes = [IsAuthenticated, IsSuperAdmin]

    def post(self, request, pk):
        req = FiscalReviewRequest.objects.select_related("company", "queue_item").filter(pk=pk).first()
        if not req:
            return Response({"detail": "Solicitud de revisión no encontrada."}, status=status.HTTP_404_NOT_FOUND)

        action = (request.data.get("action") or "").strip()
        notes = (request.data.get("notes") or "").strip()
        now = timezone.now()
        history = list(req.history or [])

        if action == "assign_to_me":
            req.assigned_to = request.user
            if req.status in (FiscalReviewRequest.STATUS_REGISTERED, FiscalReviewRequest.STATUS_PENDING_ASSIGNMENT):
                req.status = FiscalReviewRequest.STATUS_IN_REVIEW
            history.append(
                {
                    "at": now.isoformat(),
                    "event": "assigned",
                    "by": request.user.email,
                    "detail": f"Asignada a {request.user.full_name or request.user.email}.",
                }
            )
        elif action == "needs_info":
            if not notes:
                return Response({"detail": "Debes indicar qué información adicional se requiere."}, status=status.HTTP_400_BAD_REQUEST)
            req.status = FiscalReviewRequest.STATUS_NEEDS_INFO
            req.resolution_notes = notes
            history.append({"at": now.isoformat(), "event": "needs_info", "by": request.user.email, "detail": notes})
        elif action == "resolve":
            if not notes:
                return Response({"detail": "Debes registrar las observaciones de resolución."}, status=status.HTTP_400_BAD_REQUEST)
            req.status = FiscalReviewRequest.STATUS_RESOLVED
            req.resolution_notes = notes
            req.resolution_outcome = "resolved_by_support"
            req.resolved_at = now
            if not req.assigned_to_id:
                req.assigned_to = request.user
            history.append({"at": now.isoformat(), "event": "resolved", "by": request.user.email, "detail": notes})
        elif action == "close":
            req.status = FiscalReviewRequest.STATUS_CLOSED
            if notes:
                req.resolution_notes = notes
            history.append({"at": now.isoformat(), "event": "closed", "by": request.user.email, "detail": notes or "Cerrada."})
        else:
            return Response({"detail": "Acción no soportada."}, status=status.HTTP_400_BAD_REQUEST)

        req.history = history[-25:]
        req.save()
        AuditLog.objects.create(
            actor=request.user,
            tenant=req.company.tenant if req.company_id else None,
            action=f"contingency.review_{action}",
            entity="FiscalReviewRequest",
            status="info",
            message=f"Solicitud {req.reference} -> {req.get_status_display()}",
            metadata={"review_id": str(req.id), "reference": req.reference},
        )
        return Response({"review_request": _serialize_review_request(req)})
