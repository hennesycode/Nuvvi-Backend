from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.dian.matias_service import decrypt_secret, matias_request
from apps.dian.models import MatiasConnection

from .contingency_classifier import FiscalErrorClassification
from .models import (
    ContingencyAutomationConfig,
    ContingencyIncident,
    FiscalServiceState,
)

logger = logging.getLogger(__name__)

_CACHE_TTL_SECONDS = 300
_UNSTABLE_THRESHOLD = 2
_OUTAGE_THRESHOLD = 3
_RECOVERY_SUCCESS_THRESHOLD = 2


def _cache_key(service: str, environment: str) -> str:
    return f"nuvvi:fiscal_health:{environment}:{service}"


class FiscalNotificationService:
    """Deduplicated alert dispatcher for fiscal outages, recoveries, and documents needing attention."""

    @classmethod
    def notify_incident_transition(
        cls,
        *,
        event_kind: str,
        environment: str,
        service: str,
        message: str,
        incident: ContingencyIncident | None = None,
        company=None,
        actor=None,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        dedup_id = str(incident.id) if incident else f"{service}:{environment}"
        dedup_key = f"nuvvi:fiscal_notify:{environment}:{event_kind}:{dedup_id}"
        if cache.get(dedup_key):
            return False
        cache.set(dedup_key, "1", timeout=600)

        try:
            tenant = getattr(company, "tenant", None) if company else None
            AuditLog.objects.create(
                actor=actor,
                tenant=tenant,
                action=f"contingency.{event_kind}",
                entity="ContingencyIncident",
                status="warning" if "outage" in event_kind or "attention" in event_kind else "info",
                message=message[:500],
                metadata={
                    "environment": environment,
                    "service": service,
                    "incident_id": str(incident.id) if incident else None,
                    **(metadata or {}),
                },
            )
        except Exception:
            logger.exception("Failed writing AuditLog for contingency notification")

        return True


class FiscalHealthMonitor:
    """Centralized Redis + MySQL state machine for DIAN, MATIAS, Brevo, and R2 health."""

    SERVICES = (
        FiscalServiceState.SERVICE_DIAN,
        FiscalServiceState.SERVICE_MATIAS,
        FiscalServiceState.SERVICE_BREVO,
        FiscalServiceState.SERVICE_R2,
    )

    @classmethod
    def _serialize_state(cls, state: FiscalServiceState) -> dict[str, Any]:
        return {
            "service": state.service,
            "service_label": state.get_service_display(),
            "environment": state.environment,
            "status": state.status,
            "status_label": state.get_status_display(),
            "consecutive_failures": state.consecutive_failures,
            "consecutive_successes": state.consecutive_successes,
            "last_error_code": state.last_error_code,
            "last_error_message": state.last_error_message,
            "last_checked_at": state.last_checked_at.isoformat() if state.last_checked_at else None,
            "last_transition_at": state.last_transition_at.isoformat() if state.last_transition_at else None,
            "evidence": state.evidence or {},
        }

    @classmethod
    def get_or_init_state(cls, service: str, environment: str = "sandbox") -> FiscalServiceState:
        state, _ = FiscalServiceState.objects.get_or_create(
            service=service,
            environment=environment,
            defaults={
                "status": FiscalServiceState.STATUS_OPERATIONAL,
                "last_checked_at": timezone.now(),
            },
        )
        return state

    @classmethod
    def get_service_snapshot(cls, service: str, environment: str = "sandbox") -> dict[str, Any]:
        cached = cache.get(_cache_key(service, environment))
        if isinstance(cached, dict) and cached.get("service") == service:
            return cached
        state = cls.get_or_init_state(service, environment)
        data = cls._serialize_state(state)
        cache.set(_cache_key(service, environment), data, timeout=_CACHE_TTL_SECONDS)
        return data

    @classmethod
    def record_success(
        cls,
        service: str,
        environment: str = "sandbox",
        *,
        evidence: dict[str, Any] | None = None,
    ) -> FiscalServiceState:
        now = timezone.now()
        with transaction.atomic():
            state, _ = FiscalServiceState.objects.select_for_update().get_or_create(
                service=service,
                environment=environment,
                defaults={"status": FiscalServiceState.STATUS_OPERATIONAL},
            )
            prev_status = state.status
            state.consecutive_failures = 0
            state.consecutive_successes = (state.consecutive_successes or 0) + 1
            state.last_checked_at = now
            if evidence:
                state.evidence = {**(state.evidence or {}), **evidence}

            new_status = prev_status
            if prev_status == FiscalServiceState.STATUS_OUTAGE:
                new_status = (
                    FiscalServiceState.STATUS_OPERATIONAL
                    if state.consecutive_successes >= _RECOVERY_SUCCESS_THRESHOLD
                    else FiscalServiceState.STATUS_RECOVERING
                )
            elif prev_status in (
                FiscalServiceState.STATUS_RECOVERING,
                FiscalServiceState.STATUS_UNSTABLE,
                FiscalServiceState.STATUS_DEGRADED,
            ):
                if state.consecutive_successes >= _RECOVERY_SUCCESS_THRESHOLD or prev_status == FiscalServiceState.STATUS_DEGRADED:
                    new_status = FiscalServiceState.STATUS_OPERATIONAL

            if new_status != prev_status:
                state.status = new_status
                state.last_transition_at = now
                if new_status == FiscalServiceState.STATUS_OPERATIONAL:
                    state.last_error_code = ""
                    state.last_error_message = ""
                    cls._resolve_global_incidents(service=service, environment=environment, now=now)
                    FiscalNotificationService.notify_incident_transition(
                        event_kind="service_recovered",
                        environment=environment,
                        service=service,
                        message=f"Servicio {state.get_service_display()} ({environment}) restablecido y operativo.",
                    )

            if new_status != prev_status and new_status in (
                FiscalServiceState.STATUS_RECOVERING,
                FiscalServiceState.STATUS_OPERATIONAL,
            ):
                dispatch_key = f"nuvvi:fiscal_recovery_dispatch:{environment}"
                if cache.add(dispatch_key, "1", timeout=20):
                    transaction.on_commit(lambda: cls._trigger_immediate_recovery(environment))

            state.save()

        cache.set(_cache_key(service, environment), cls._serialize_state(state), timeout=_CACHE_TTL_SECONDS)
        return state

    @staticmethod
    def _trigger_immediate_recovery(environment: str) -> None:
        try:
            from .tasks import process_contingency_queue_task

            process_contingency_queue_task.delay(batch_size=20, environment=environment)
        except Exception:
            logger.exception("Failed dispatching immediate contingency recovery for %s", environment)

    @classmethod
    def record_failure(
        cls,
        service: str,
        environment: str = "sandbox",
        *,
        classification: FiscalErrorClassification,
        evidence: dict[str, Any] | None = None,
    ) -> FiscalServiceState:
        now = timezone.now()
        with transaction.atomic():
            state, _ = FiscalServiceState.objects.select_for_update().get_or_create(
                service=service,
                environment=environment,
                defaults={"status": FiscalServiceState.STATUS_OPERATIONAL},
            )
            prev_status = state.status
            state.consecutive_successes = 0
            state.consecutive_failures = (state.consecutive_failures or 0) + 1
            state.last_checked_at = now
            state.last_error_code = classification.error_code[:80]
            state.last_error_message = classification.summary[:500]
            if evidence:
                state.evidence = {**(state.evidence or {}), **evidence}

            new_status = prev_status
            if state.consecutive_failures >= _OUTAGE_THRESHOLD:
                new_status = FiscalServiceState.STATUS_OUTAGE
            elif state.consecutive_failures >= _UNSTABLE_THRESHOLD:
                new_status = FiscalServiceState.STATUS_UNSTABLE
            else:
                if prev_status == FiscalServiceState.STATUS_OPERATIONAL:
                    new_status = FiscalServiceState.STATUS_DEGRADED

            if new_status != prev_status:
                state.status = new_status
                state.last_transition_at = now

            state.save()

            if new_status == FiscalServiceState.STATUS_OUTAGE:
                incident, created = cls._ensure_global_incident(
                    service=service,
                    environment=environment,
                    classification=classification,
                )
                if created:
                    FiscalNotificationService.notify_incident_transition(
                        event_kind="outage_detected",
                        environment=environment,
                        service=service,
                        incident=incident,
                        message=f"Contingencia detectada en {state.get_service_display()} ({environment}): {classification.summary}",
                    )

        cache.set(_cache_key(service, environment), cls._serialize_state(state), timeout=_CACHE_TTL_SECONDS)
        return state

    @classmethod
    def _ensure_global_incident(
        cls,
        *,
        service: str,
        environment: str,
        classification: FiscalErrorClassification,
    ) -> tuple[ContingencyIncident, bool]:
        existing = ContingencyIncident.objects.filter(
            company__isnull=True,
            environment=environment,
            service=service,
            status__in=[ContingencyIncident.STATUS_ACTIVE, ContingencyIncident.STATUS_RECOVERING],
        ).first()
        if existing:
            return existing, False

        inc_type = ContingencyIncident.TYPE_OTHER
        if service == FiscalServiceState.SERVICE_DIAN:
            inc_type = (
                ContingencyIncident.TYPE_DIAN_TIMEOUT
                if classification.category == "dian_timeout"
                else ContingencyIncident.TYPE_DIAN_OUTAGE
            )
        elif service == FiscalServiceState.SERVICE_MATIAS:
            inc_type = ContingencyIncident.TYPE_MATIAS_UNAVAILABLE

        incident = ContingencyIncident.objects.create(
            company=None,
            environment=environment,
            service=service,
            incident_type=inc_type,
            status=ContingencyIncident.STATUS_ACTIVE,
            title=f"Incidencia en {service.upper()} ({environment})",
            reason=classification.summary,
            evidence={"error_code": classification.error_code, "category": classification.category},
        )
        return incident, True

    @classmethod
    def _resolve_global_incidents(cls, *, service: str, environment: str, now) -> None:
        ContingencyIncident.objects.filter(
            company__isnull=True,
            environment=environment,
            service=service,
            status__in=[ContingencyIncident.STATUS_ACTIVE, ContingencyIncident.STATUS_RECOVERING],
        ).update(
            status=ContingencyIncident.STATUS_RESOLVED,
            resolved_at=now,
        )

    @classmethod
    def check_matias_connectivity(cls, environment: str = "sandbox") -> dict[str, Any]:
        """Centralized lightweight probe using one active MatiasConnection for the environment."""
        conn = (
            MatiasConnection.objects.filter(environment=environment, enabled=True)
            .exclude(encrypted_access_token="")
            .order_by("-updated_at")
            .first()
        )
        if not conn:
            return {
                "checked": False,
                "reason": "no_enabled_connection",
                "environment": environment,
            }

        try:
            token = decrypt_secret(conn.encrypted_access_token)
            res = matias_request(conn, "/document-type", method="GET", token=token, timeout=10)
            sc = res.get("status_code") or 0
            if res.get("ok") and 200 <= sc < 300:
                state = cls.record_success(
                    FiscalServiceState.SERVICE_MATIAS,
                    environment,
                    evidence={"probe": "GET /document-type", "status_code": sc},
                )
                return {"checked": True, "ok": True, "status": state.status, "environment": environment}

            from .contingency_classifier import FiscalErrorClassifier
            err_type = str(res.get("error_type") or "")
            err_msg = str(res.get("error") or res.get("data") or "")[:300]
            classification = FiscalErrorClassifier.classify(
                http_status=sc if isinstance(sc, int) and sc > 0 else None,
                message=err_msg,
                is_timeout="TIMEOUT" in err_type.upper() or "timeout" in err_msg.lower(),
                is_network_error=err_type in ("EXCEPTION", "NETWORK_ERROR") or sc == 0,
            )
            if classification.affects_matias_health:
                state = cls.record_failure(
                    FiscalServiceState.SERVICE_MATIAS,
                    environment,
                    classification=classification,
                    evidence={"probe": "GET /document-type", "status_code": sc},
                )
                return {"checked": True, "ok": False, "status": state.status, "environment": environment}
            return {"checked": True, "ok": True, "status": "operational", "environment": environment, "note": classification.error_code}
        except Exception as exc:
            from .contingency_classifier import FiscalErrorClassifier
            classification = FiscalErrorClassifier.classify(
                is_timeout="timeout" in str(exc).lower(),
                is_network_error=True,
                message=str(exc),
            )
            state = cls.record_failure(
                FiscalServiceState.SERVICE_MATIAS,
                environment,
                classification=classification,
                evidence={"probe": "GET /document-type", "exception": str(exc)[:200]},
            )
            return {"checked": True, "ok": False, "status": state.status, "environment": environment}

    @classmethod
    def get_status_summary(cls, environment: str = "sandbox", *, company=None) -> dict[str, Any]:
        services = [cls.get_service_snapshot(svc, environment) for svc in cls.SERVICES]
        statuses = {s["status"] for s in services}
        if FiscalServiceState.STATUS_OUTAGE in statuses:
            overall_status = FiscalServiceState.STATUS_OUTAGE
        elif FiscalServiceState.STATUS_RECOVERING in statuses:
            overall_status = FiscalServiceState.STATUS_RECOVERING
        elif FiscalServiceState.STATUS_UNSTABLE in statuses:
            overall_status = FiscalServiceState.STATUS_UNSTABLE
        elif FiscalServiceState.STATUS_DEGRADED in statuses:
            overall_status = FiscalServiceState.STATUS_DEGRADED
        else:
            overall_status = FiscalServiceState.STATUS_OPERATIONAL

        active_incidents_qs = ContingencyIncident.objects.filter(
            environment=environment,
            status__in=[ContingencyIncident.STATUS_ACTIVE, ContingencyIncident.STATUS_RECOVERING],
        )
        if company is not None:
            from django.db.models import Q
            active_incidents_qs = active_incidents_qs.filter(Q(company=company) | Q(company__isnull=True))

        return {
            "environment": environment,
            "overall_status": overall_status,
            "services": services,
            "active_incidents_count": active_incidents_qs.count(),
        }
