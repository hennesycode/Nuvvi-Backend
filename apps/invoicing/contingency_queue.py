from __future__ import annotations

import logging
import random
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from .contingency_classifier import FiscalErrorClassification
from .contingency_monitor import FiscalHealthMonitor, FiscalNotificationService
from .models import (
    ContingencyAutomationConfig,
    ContingencyIncident,
    ContingencyQueueItem,
    ElectronicNote,
    ElectronicNoteEmissionAttempt,
    FiscalServiceState,
    InvoiceEmissionAttempt,
    SalesInvoice,
)

logger = logging.getLogger(__name__)

BOGOTA_TZ = ZoneInfo("America/Bogota")
_STALE_LOCK_MINUTES = 5


def compute_dian_deadline(from_dt=None):
    base = from_dt or timezone.now()
    return base.astimezone(BOGOTA_TZ) + timedelta(hours=48)


def _compute_next_retry_at(protocol: str, retry_count: int, now=None):
    base_now = now or timezone.now()
    if protocol == "2m_3x" and retry_count < 3:
        delay = 120
    elif protocol == "5s_3x" and retry_count < 3:
        delay = 5 * (retry_count + 1)
    else:
        delay = min(1800, 30 * (2 ** min(retry_count, 6)))
    jitter = random.randint(0, 10) if delay >= 30 else 0
    return base_now + timedelta(seconds=delay + jitter)


def get_company_contingency_config(company) -> ContingencyAutomationConfig | None:
    if company is None:
        return None
    config, _ = ContingencyAutomationConfig.objects.get_or_create(company=company)
    return config


class ContingencyEngine:
    """Coordinates classification, incident tracking, and durable MySQL queueing."""

    @classmethod
    def enqueue_from_failure(
        cls,
        *,
        company,
        environment: str,
        document_kind: str,
        invoice: SalesInvoice | None = None,
        note: ElectronicNote | None = None,
        attempt_id: str = "",
        idempotency_key: str = "",
        classification: FiscalErrorClassification,
        raw_error: str = "",
        actor=None,
    ) -> ContingencyQueueItem | None:
        if classification.affects_dian_health:
            FiscalHealthMonitor.record_failure(
                FiscalServiceState.SERVICE_DIAN,
                environment,
                classification=classification,
                evidence={"document_kind": document_kind, "attempt_id": str(attempt_id)},
            )
        elif classification.affects_matias_health:
            FiscalHealthMonitor.record_failure(
                FiscalServiceState.SERVICE_MATIAS,
                environment,
                classification=classification,
                evidence={"document_kind": document_kind, "attempt_id": str(attempt_id)},
            )

        if not classification.retryable and not classification.reconcile_first:
            return None

        config = get_company_contingency_config(company)
        if config and not config.auto_queue_enabled:
            return None

        now = timezone.now()
        deadline = compute_dian_deadline(now)
        deadline_basis = (
            "dian_restoration_48h"
            if classification.category in ("dian_outage", "dian_timeout")
            else "facturador_48h"
        )
        next_retry = _compute_next_retry_at(classification.dian_protocol, 0, now=now)

        active_incident = (
            ContingencyIncident.objects.filter(
                environment=environment,
                status__in=[ContingencyIncident.STATUS_ACTIVE, ContingencyIncident.STATUS_RECOVERING],
            )
            .filter(Q(company=company) | Q(company__isnull=True))
            .order_by("-company_id", "-started_at")
            .first()
        )

        initial_status = (
            ContingencyQueueItem.STATUS_PENDING_RECONCILIATION
            if classification.reconcile_first
            else ContingencyQueueItem.STATUS_QUEUED
        )

        with transaction.atomic():
            lookup: dict[str, Any] = {
                "company": company,
                "environment": environment,
                "document_kind": document_kind,
                "status__in": [
                    ContingencyQueueItem.STATUS_PENDING_RECONCILIATION,
                    ContingencyQueueItem.STATUS_QUEUED,
                    ContingencyQueueItem.STATUS_RETRYING,
                    ContingencyQueueItem.STATUS_PROCESSING,
                    ContingencyQueueItem.STATUS_REQUIRES_ATTENTION,
                ],
            }
            if invoice is not None:
                lookup["invoice"] = invoice
            elif note is not None:
                lookup["note"] = note

            existing = ContingencyQueueItem.objects.select_for_update().filter(**lookup).first()
            if existing:
                existing.attempt_id = str(attempt_id or existing.attempt_id)
                existing.idempotency_key = idempotency_key or existing.idempotency_key
                existing.failure_category = classification.category
                existing.last_error_code = classification.error_code[:80]
                existing.last_error_message = (raw_error or classification.summary)[:1000]
                existing.status = initial_status
                existing.next_retry_at = next_retry
                if active_incident and not existing.incident_id:
                    existing.incident = active_incident
                existing.save(
                    update_fields=[
                        "attempt_id",
                        "idempotency_key",
                        "failure_category",
                        "last_error_code",
                        "last_error_message",
                        "status",
                        "next_retry_at",
                        "incident",
                        "updated_at",
                    ]
                )
                return existing

            item = ContingencyQueueItem.objects.create(
                company=company,
                environment=environment,
                incident=active_incident,
                document_kind=document_kind,
                invoice=invoice,
                note=note,
                attempt_id=str(attempt_id or ""),
                idempotency_key=idempotency_key or "",
                status=initial_status,
                priority=50,
                failure_category=classification.category,
                last_error_code=classification.error_code[:80],
                last_error_message=(raw_error or classification.summary)[:1000],
                retry_count=0,
                max_retries=config.max_auto_retries if config else 12,
                next_retry_at=next_retry,
                deadline_at=deadline,
                metadata={
                    "dian_protocol": classification.dian_protocol,
                    "deadline_basis": deadline_basis,
                },
            )
            if active_incident:
                ContingencyIncident.objects.filter(pk=active_incident.pk).update(
                    total_documents_queued=F("total_documents_queued") + 1
                )

        return item

    @classmethod
    def mark_regularized_for_document(
        cls,
        *,
        invoice: SalesInvoice | None = None,
        note: ElectronicNote | None = None,
    ) -> int:
        now = timezone.now()
        qs = ContingencyQueueItem.objects.filter(
            status__in=[
                ContingencyQueueItem.STATUS_PENDING_RECONCILIATION,
                ContingencyQueueItem.STATUS_QUEUED,
                ContingencyQueueItem.STATUS_RETRYING,
                ContingencyQueueItem.STATUS_PROCESSING,
                ContingencyQueueItem.STATUS_REQUIRES_ATTENTION,
            ]
        )
        if invoice is not None:
            qs = qs.filter(invoice=invoice)
        elif note is not None:
            qs = qs.filter(note=note)
        else:
            return 0

        items = list(qs.select_related("incident"))
        if not items:
            return 0

        incident_ids = {it.incident_id for it in items if it.incident_id}
        updated = qs.update(
            status=ContingencyQueueItem.STATUS_REGULARIZED,
            regularized_at=now,
            locked_by="",
            locked_at=None,
            updated_at=now,
        )
        for inc_id in incident_ids:
            ContingencyIncident.objects.filter(pk=inc_id).update(
                total_documents_recovered=F("total_documents_recovered") + 1
            )
        return updated


class DocumentRecoveryService:
    """Safely reconciles uncertain documents before any retransmission, without duplicate side effects."""

    @classmethod
    def recover_item(cls, item_id, *, force: bool = False, actor=None, worker_id: str = "worker") -> dict[str, Any]:
        now = timezone.now()
        with transaction.atomic():
            item = (
                ContingencyQueueItem.objects.select_for_update(skip_locked=True)
                .select_related("company", "invoice", "note", "incident")
                .filter(pk=item_id)
                .first()
            )
            if not item:
                return {"status": "skipped", "reason": "locked_or_missing"}
            if item.status in (ContingencyQueueItem.STATUS_REGULARIZED, ContingencyQueueItem.STATUS_CANCELLED):
                return {"status": item.status, "reason": "already_terminal"}

            config = get_company_contingency_config(item.company)
            if not force and config and config.queue_paused:
                return {"status": "paused", "reason": "company_queue_paused"}

            item.status = ContingencyQueueItem.STATUS_PROCESSING
            item.locked_by = worker_id[:80]
            item.locked_at = now
            item.last_checked_at = now
            item.save(update_fields=["status", "locked_by", "locked_at", "last_checked_at", "updated_at"])

        try:
            if item.document_kind == ContingencyQueueItem.KIND_INVOICE:
                return cls._recover_invoice_item(item, force=force, actor=actor)
            return cls._recover_note_item(item, force=force, actor=actor)
        except Exception as exc:
            logger.exception("Unexpected error recovering contingency item %s", item.id)
            cls._schedule_retry_or_attention(
                item,
                error_code="RECOVERY_EXCEPTION",
                error_message=str(exc),
                protocol="5s_3x",
            )
            return {"status": "error", "error": str(exc)}

    @classmethod
    def _recover_invoice_item(cls, item: ContingencyQueueItem, *, force: bool, actor=None) -> dict[str, Any]:
        from .emission import process_attempt, reconcile_attempt

        invoice = item.invoice
        if not invoice:
            item.status = ContingencyQueueItem.STATUS_CANCELLED
            item.save(update_fields=["status", "updated_at"])
            return {"status": "cancelled", "reason": "invoice_missing"}

        if invoice.status == SalesInvoice.STATUS_VALIDATED:
            ContingencyEngine.mark_regularized_for_document(invoice=invoice)
            return {"status": "regularized", "invoice_status": invoice.status}

        attempt = None
        if item.attempt_id:
            attempt = InvoiceEmissionAttempt.objects.filter(pk=item.attempt_id).first()
        if attempt is None:
            attempt = invoice.emission_attempts.order_by("-created_at").first()
        if attempt is None:
            cls._schedule_retry_or_attention(
                item,
                error_code="ATTEMPT_MISSING",
                error_message="No se encontró un intento de emisión asociado a la factura.",
                protocol="none",
                force_attention=True,
                counter_kind="none",
            )
            return {"status": "requires_attention", "reason": "attempt_missing"}

        reconciled_only = bool(attempt.matias_uuid)
        # Step 1: ALWAYS reconcile first if matias_uuid exists or status is uncertain/sending
        if attempt.matias_uuid or attempt.status == InvoiceEmissionAttempt.STATUS_UNCERTAIN:
            reconcile_attempt(attempt.id, actor=actor)
            invoice.refresh_from_db()
            attempt.refresh_from_db()
            if invoice.status == SalesInvoice.STATUS_VALIDATED:
                FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_DIAN, item.environment)
                FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_MATIAS, item.environment)
                ContingencyEngine.mark_regularized_for_document(invoice=invoice)
                return {"status": "regularized", "invoice_status": invoice.status}
            if invoice.status == SalesInvoice.STATUS_REJECTED or attempt.status == InvoiceEmissionAttempt.STATUS_REJECTED:
                cls._schedule_retry_or_attention(
                    item,
                    error_code=attempt.provider_code or "DIAN_REJECTED",
                    error_message=attempt.message or "Documento rechazado por validación fiscal.",
                    protocol="none",
                    force_attention=True,
                )
                return {"status": "requires_attention", "invoice_status": invoice.status}

        # Step 2: Only re-attempt transmission if no provider acceptance happened yet & auto_transmit_on_recovery is enabled
        config = get_company_contingency_config(item.company)
        if not force and config and not config.auto_transmit_on_recovery:
            cls._schedule_retry_or_attention(
                item,
                error_code="AUTO_TRANSMIT_DISABLED",
                error_message="Transmisión automática deshabilitada en configuración.",
                protocol="2m_3x",
            )
            return {"status": "queued", "reason": "auto_transmit_disabled"}

        if not attempt.matias_uuid and attempt.status in (
            InvoiceEmissionAttempt.STATUS_QUEUED,
            InvoiceEmissionAttempt.STATUS_SENDING,
            InvoiceEmissionAttempt.STATUS_UNCERTAIN,
            InvoiceEmissionAttempt.STATUS_FAILED,
        ):
            process_attempt(attempt.id, actor=actor)
            invoice.refresh_from_db()
            attempt.refresh_from_db()
            if invoice.status == SalesInvoice.STATUS_VALIDATED:
                FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_DIAN, item.environment)
                FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_MATIAS, item.environment)
                ContingencyEngine.mark_regularized_for_document(invoice=invoice)
                return {"status": "regularized", "invoice_status": invoice.status}
            if invoice.status == SalesInvoice.STATUS_REJECTED:
                cls._schedule_retry_or_attention(
                    item,
                    error_code=attempt.provider_code or "DIAN_REJECTED",
                    error_message=attempt.message or "Documento rechazado.",
                    protocol="none",
                    force_attention=True,
                )
                return {"status": "requires_attention", "invoice_status": invoice.status}

        cls._schedule_retry_or_attention(
            item,
            error_code=attempt.provider_code or item.last_error_code or "PENDING_CONFIRMATION",
            error_message=attempt.message or item.last_error_message or "Pendiente de confirmación fiscal.",
            protocol=(item.metadata or {}).get("dian_protocol", "2m_3x"),
            counter_kind="reconcile" if reconciled_only else "transmit",
            has_remote_uuid=bool(attempt.matias_uuid),
        )
        return {"status": item.status, "invoice_status": invoice.status}

    @classmethod
    def _recover_note_item(cls, item: ContingencyQueueItem, *, force: bool, actor=None) -> dict[str, Any]:
        from .notes_emission import process_note_attempt, reconcile_note_attempt

        note = item.note
        if not note:
            item.status = ContingencyQueueItem.STATUS_CANCELLED
            item.save(update_fields=["status", "updated_at"])
            return {"status": "cancelled", "reason": "note_missing"}

        if note.status == ElectronicNote.STATUS_VALIDATED:
            ContingencyEngine.mark_regularized_for_document(note=note)
            return {"status": "regularized", "note_status": note.status}

        attempt = None
        if item.attempt_id:
            attempt = ElectronicNoteEmissionAttempt.objects.filter(pk=item.attempt_id).first()
        if attempt is None:
            attempt = note.emission_attempts.order_by("-created_at").first()
        if attempt is None:
            cls._schedule_retry_or_attention(
                item,
                error_code="ATTEMPT_MISSING",
                error_message="No se encontró un intento de emisión asociado a la nota electrónica.",
                protocol="none",
                force_attention=True,
                counter_kind="none",
            )
            return {"status": "requires_attention", "reason": "attempt_missing"}

        reconciled_only = bool(attempt.matias_uuid or attempt.zip_key)
        if attempt.matias_uuid or attempt.zip_key or attempt.status == ElectronicNoteEmissionAttempt.STATUS_UNCERTAIN:
            reconcile_note_attempt(attempt.id, actor=actor)
            note.refresh_from_db()
            attempt.refresh_from_db()
            if note.status == ElectronicNote.STATUS_VALIDATED:
                FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_DIAN, item.environment)
                FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_MATIAS, item.environment)
                ContingencyEngine.mark_regularized_for_document(note=note)
                return {"status": "regularized", "note_status": note.status}
            if note.status == ElectronicNote.STATUS_REJECTED or attempt.status == ElectronicNoteEmissionAttempt.STATUS_REJECTED:
                cls._schedule_retry_or_attention(
                    item,
                    error_code="DIAN_REJECTED",
                    error_message=attempt.message or "Nota rechazada por validación fiscal.",
                    protocol="none",
                    force_attention=True,
                )
                return {"status": "requires_attention", "note_status": note.status}

        config = get_company_contingency_config(item.company)
        if not force and config and not config.auto_transmit_on_recovery:
            cls._schedule_retry_or_attention(
                item,
                error_code="AUTO_TRANSMIT_DISABLED",
                error_message="Transmisión automática deshabilitada.",
                protocol="2m_3x",
            )
            return {"status": "queued", "reason": "auto_transmit_disabled"}

        if not attempt.matias_uuid and attempt.status in (
            ElectronicNoteEmissionAttempt.STATUS_QUEUED,
            ElectronicNoteEmissionAttempt.STATUS_SENDING,
            ElectronicNoteEmissionAttempt.STATUS_UNCERTAIN,
            ElectronicNoteEmissionAttempt.STATUS_FAILED,
        ):
            process_note_attempt(attempt.id, actor=actor)
            note.refresh_from_db()
            attempt.refresh_from_db()
            if note.status == ElectronicNote.STATUS_VALIDATED:
                FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_DIAN, item.environment)
                FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_MATIAS, item.environment)
                ContingencyEngine.mark_regularized_for_document(note=note)
                return {"status": "regularized", "note_status": note.status}
            if note.status == ElectronicNote.STATUS_REJECTED:
                cls._schedule_retry_or_attention(
                    item,
                    error_code="DIAN_REJECTED",
                    error_message=attempt.message or "Nota rechazada.",
                    protocol="none",
                    force_attention=True,
                )
                return {"status": "requires_attention", "note_status": note.status}

        cls._schedule_retry_or_attention(
            item,
            error_code=item.last_error_code or "PENDING_CONFIRMATION",
            error_message=attempt.message or item.last_error_message or "Pendiente de confirmación fiscal.",
            protocol=(item.metadata or {}).get("dian_protocol", "2m_3x"),
            counter_kind="reconcile" if reconciled_only else "transmit",
            has_remote_uuid=bool(attempt.matias_uuid),
        )
        return {"status": item.status, "note_status": note.status}

    @classmethod
    def _schedule_retry_or_attention(
        cls,
        item: ContingencyQueueItem,
        *,
        error_code: str,
        error_message: str,
        protocol: str = "5s_3x",
        force_attention: bool = False,
        counter_kind: str = "transmit",
        has_remote_uuid: bool = False,
    ) -> None:
        now = timezone.now()
        max_r = item.max_retries or 12
        meta = dict(item.metadata or {})
        tx_attempts = int(meta.get("transmission_attempts", min(item.retry_count or 0, max_r)))
        rec_checks = int(meta.get("reconciliation_checks", 0))

        if counter_kind == "transmit":
            tx_attempts = min(tx_attempts + 1, max_r)
            meta["transmission_attempts"] = tx_attempts
            item.retry_count = tx_attempts
        elif counter_kind == "reconcile":
            rec_checks += 1
            meta["reconciliation_checks"] = rec_checks
            item.retry_count = min(tx_attempts, max_r)
        else:
            item.retry_count = min(tx_attempts, max_r)

        item.metadata = meta
        item.last_error_code = (error_code or "")[:80]
        item.last_error_message = (error_message or "")[:1000]
        item.locked_by = ""
        item.locked_at = None

        exhausted_tx = counter_kind == "transmit" and tx_attempts >= max_r and not has_remote_uuid
        exhausted_reconcile = counter_kind == "reconcile" and rec_checks >= 60

        if force_attention or exhausted_tx or exhausted_reconcile:
            item.status = ContingencyQueueItem.STATUS_REQUIRES_ATTENTION
            item.next_retry_at = None
            FiscalNotificationService.notify_incident_transition(
                event_kind="document_requires_attention",
                environment=item.environment,
                service=FiscalServiceState.SERVICE_DIAN,
                incident=item.incident,
                company=item.company,
                message=f"Documento en contingencia requiere atención: {item.last_error_code} — {item.last_error_message}",
                metadata={"queue_item_id": str(item.id), "document_kind": item.document_kind},
            )
        elif has_remote_uuid and counter_kind == "reconcile":
            item.status = ContingencyQueueItem.STATUS_PENDING_RECONCILIATION
            item.next_retry_at = now + timedelta(minutes=2 if rec_checks < 5 else 5)
            if item.deadline_at and (item.deadline_at - now) <= timedelta(hours=6):
                item.priority = max(item.priority or 50, 100)
        else:
            item.status = ContingencyQueueItem.STATUS_RETRYING
            item.next_retry_at = _compute_next_retry_at(protocol, item.retry_count, now=now)
            if item.deadline_at and (item.deadline_at - now) <= timedelta(hours=6):
                item.priority = max(item.priority or 50, 100)

        item.save(
            update_fields=[
                "retry_count",
                "metadata",
                "last_error_code",
                "last_error_message",
                "locked_by",
                "locked_at",
                "status",
                "next_retry_at",
                "priority",
                "updated_at",
            ]
        )


class AutomaticTransmissionQueue:
    """Bounded, lock-safe runner for due ContingencyQueueItem entries."""

    @classmethod
    def process_due_items(
        cls,
        *,
        batch_size: int = 20,
        company=None,
        environment: str | None = None,
        worker_id: str = "celery-beat",
    ) -> dict[str, int]:
        now = timezone.now()

        # Release stale locks from crashed workers
        stale_cutoff = now - timedelta(minutes=_STALE_LOCK_MINUTES)
        ContingencyQueueItem.objects.filter(
            status=ContingencyQueueItem.STATUS_PROCESSING,
            locked_at__lt=stale_cutoff,
        ).update(
            status=ContingencyQueueItem.STATUS_RETRYING,
            locked_by="",
            locked_at=None,
            updated_at=now,
        )

        # Escalate priority for items within 6 hours of the 48h target deadline
        near_deadline = now + timedelta(hours=6)
        ContingencyQueueItem.objects.filter(
            status__in=[
                ContingencyQueueItem.STATUS_PENDING_RECONCILIATION,
                ContingencyQueueItem.STATUS_QUEUED,
                ContingencyQueueItem.STATUS_RETRYING,
            ],
            deadline_at__isnull=False,
            deadline_at__lte=near_deadline,
            priority__lt=100,
        ).update(priority=100)

        qs = ContingencyQueueItem.objects.filter(
            status__in=[
                ContingencyQueueItem.STATUS_PENDING_RECONCILIATION,
                ContingencyQueueItem.STATUS_QUEUED,
                ContingencyQueueItem.STATUS_RETRYING,
            ]
        ).filter(Q(next_retry_at__isnull=True) | Q(next_retry_at__lte=now))

        if company is not None:
            qs = qs.filter(company=company)
        if environment is not None:
            qs = qs.filter(environment=environment)

        due_ids = list(
            qs.order_by("-priority", "next_retry_at", "created_at").values_list("id", flat=True)[:batch_size]
        )

        stats = {"checked": len(due_ids), "regularized": 0, "retrying": 0, "attention": 0, "skipped": 0}
        for qid in due_ids:
            res = DocumentRecoveryService.recover_item(qid, worker_id=worker_id)
            st = res.get("status")
            if st == "regularized":
                stats["regularized"] += 1
            elif st == "requires_attention":
                stats["attention"] += 1
            elif st in ("skipped", "paused"):
                stats["skipped"] += 1
            else:
                stats["retrying"] += 1
        return stats
