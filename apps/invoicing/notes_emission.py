"""Emisión electrónica, idempotencia, conciliación y devolución de inventario para Notas Crédito/Débito."""
from __future__ import annotations

from decimal import Decimal
from urllib.parse import urlencode
import uuid

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.billing.models import DocumentUsageRecord, SubscriptionModuleBalance
from apps.dian.matias_service import decrypt_secret, matias_request
from apps.inventory import stock_services
from apps.inventory.models import StockMovement

from .emission import (
    _active_balance,
    _connection,
    _extract_fiscal_number,
    _response_classification,
    emission_enabled_for,
)
from .fiscal import FiscalError
from .models import ElectronicNote, ElectronicNoteEmissionAttempt
from .notes import NoteError, assert_invoice_allows_electronic_note, build_note_matias_payload, resolve_note_resolution
from .notes_documents import auto_send_note_email, recover_note_documents


def reserve_note_quota(note: ElectronicNote):
    with transaction.atomic():
        locked = ElectronicNote.objects.select_for_update().get(pk=note.pk)
        if locked.status in (ElectronicNote.STATUS_SENDING, ElectronicNote.STATUS_PENDING, ElectronicNote.STATUS_VALIDATED):
            raise FiscalError("La nota ya está en proceso o validada.", code="already_emitted", status_code=409)

        if locked.quota_state not in (ElectronicNote.QUOTA_RESERVED, "platform_unlimited"):
            if getattr(locked.company, "is_platform_issuer", False):
                locked.quota_state = "platform_unlimited"
            else:
                balance = _active_balance(locked.company)
                if not balance:
                    raise FiscalError("La empresa no tiene cupo de documentos disponible.", code="quota_missing", status_code=402)
                if balance.consumed_documents + balance.committed_documents + 1 > balance.quota:
                    raise FiscalError("Cupo insuficiente para emitir la nota electrónica.", code="quota_exhausted", status_code=402)
                balance.committed_documents += 1
                balance.save(update_fields=["committed_documents", "updated_at"])
                locked.quota_state = ElectronicNote.QUOTA_RESERVED

        locked.status = ElectronicNote.STATUS_PREPARED
        locked.last_error = ""
        locked.rejection_reason = ""
        locked.save(update_fields=["quota_state", "status", "last_error", "rejection_reason", "updated_at"])
        return locked


def release_note_quota(note: ElectronicNote):
    with transaction.atomic():
        locked = ElectronicNote.objects.select_for_update().get(pk=note.pk)
        if locked.quota_state == ElectronicNote.QUOTA_RESERVED:
            balance = _active_balance(locked.company)
            if balance:
                balance.committed_documents = max(balance.committed_documents - 1, 0)
                balance.save(update_fields=["committed_documents", "updated_at"])
            locked.quota_state = ElectronicNote.QUOTA_RELEASED
            locked.save(update_fields=["quota_state", "updated_at"])


def _consume_note_quota(note: ElectronicNote):
    if note.quota_state == ElectronicNote.QUOTA_CONSUMED:
        return
    if getattr(note.company, "is_platform_issuer", False) or note.quota_state == "platform_unlimited":
        note.quota_state = ElectronicNote.QUOTA_CONSUMED
        return
    balance = _active_balance(note.company)
    if balance:
        if note.quota_state == ElectronicNote.QUOTA_RESERVED:
            balance.committed_documents = max(balance.committed_documents - 1, 0)
        balance.consumed_documents += 1
        balance.save(update_fields=["committed_documents", "consumed_documents", "updated_at"])
    note.quota_state = ElectronicNote.QUOTA_CONSUMED
    try:
        from apps.subscriptions.matias_quota_service import sync_subscription_counters_from_balance

        sync_subscription_counters_from_balance(note.company)
    except Exception:
        pass


def confirm_note_inventory(note: ElectronicNote, actor=None) -> ElectronicNote:
    """Registra entrada física al inventario solo cuando la Nota Crédito tiene devolución física confirmada."""
    note = ElectronicNote.objects.get(pk=note.pk)
    if note.note_type != ElectronicNote.TYPE_CREDIT or not note.physical_return:
        return note
    if note.inventory_state == ElectronicNote.INVENTORY_CONFIRMED:
        return note
    if not note.location_id:
        ElectronicNote.objects.filter(pk=note.pk).update(
            inventory_state=ElectronicNote.INVENTORY_FAILED,
            last_error="Falta ubicación para registrar devolución física.",
            updated_at=timezone.now(),
        )
        return ElectronicNote.objects.get(pk=note.pk)

    grouped: dict[int, Decimal] = {}
    for line in note.lines.all():
        if line.variant_id and Decimal(str(line.quantity or 0)) > Decimal("0"):
            grouped[line.variant_id] = grouped.get(line.variant_id, Decimal("0.000")) + Decimal(str(line.quantity))
    if not grouped:
        ElectronicNote.objects.filter(pk=note.pk).update(
            inventory_state=ElectronicNote.INVENTORY_NA,
            updated_at=timezone.now(),
        )
        return ElectronicNote.objects.get(pk=note.pk)

    key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"note-stock:{note.id}"))
    existing = StockMovement.objects.filter(company=note.company, idempotency_key=key).first()
    if existing and existing.status == StockMovement.CONFIRMED:
        ElectronicNote.objects.filter(pk=note.pk).update(
            inventory_received=True,
            inventory_state=ElectronicNote.INVENTORY_CONFIRMED,
            inventory_movement_id=existing.pk,
            updated_at=timezone.now(),
        )
        return ElectronicNote.objects.get(pk=note.pk)

    with transaction.atomic():
        locked = ElectronicNote.objects.select_for_update().get(pk=note.pk)
        movement = stock_services.create_draft(
            company=note.company,
            actor=actor or note.created_by,
            data={
                "movement_type": StockMovement.IN,
                "reason": "Devolución nota crédito",
                "reference": note.fiscal_number or str(note.id),
                "observations": f"Devolución física por NC {note.display_number} (Factura {note.source_invoice_number})",
                "idempotency_key": key,
                "lines": [
                    {"variant": variant_id, "location": note.location_id, "quantity": qty}
                    for variant_id, qty in grouped.items()
                ],
            },
        )
        if movement.status == StockMovement.DRAFT:
            stock_services.confirm(
                company=note.company,
                tenant=note.company.tenant,
                movement_id=movement.pk,
                actor=actor or note.created_by,
                audit=lambda _m: None,
            )
        locked.inventory_received = True
        locked.inventory_state = ElectronicNote.INVENTORY_CONFIRMED
        locked.inventory_movement_id = movement.pk
        locked.save(update_fields=["inventory_received", "inventory_state", "inventory_movement_id", "updated_at"])
        return locked


def _apply_note_accepted(note: ElectronicNote, attempt: ElectronicNoteEmissionAttempt, data: dict, actor=None):
    response = data.get("response") or {}
    cude = str(data.get("XmlDocumentKey") or response.get("XmlDocumentKey") or attempt.cude or "")
    fiscal_number = _extract_fiscal_number(data) or note.fiscal_number or note.display_number
    now = timezone.now()
    with transaction.atomic():
        locked = ElectronicNote.objects.select_for_update().get(pk=note.pk)
        locked.status = ElectronicNote.STATUS_VALIDATED
        locked.cude = cude
        locked.matias_uuid = str(data.get("uuid") or locked.matias_uuid or "")
        locked.zip_key = str(data.get("ZipKey") or locked.zip_key or "")
        locked.fiscal_number = fiscal_number
        locked.validated_at = locked.validated_at or now
        locked.last_error = ""
        locked.rejection_reason = ""
        _consume_note_quota(locked)
        locked.save()
        attempt.status = ElectronicNoteEmissionAttempt.STATUS_VALIDATED
        attempt.cude = cude
        attempt.matias_uuid = locked.matias_uuid
        attempt.zip_key = locked.zip_key
        attempt.fiscal_number = fiscal_number
        attempt.response_summary = {
            "IsValid": response.get("IsValid"),
            "StatusCode": response.get("StatusCode"),
            "StatusDescription": response.get("StatusDescription"),
            "StatusMessage": response.get("StatusMessage"),
            "XmlDocumentKey": cude,
            "qr_dian": (data.get("qr") or {}).get("qrDian") if isinstance(data.get("qr"), dict) else "",
            "qr_data": (data.get("qr") or {}).get("data") if isinstance(data.get("qr"), dict) else "",
        }
        attempt.message = str(response.get("StatusMessage") or data.get("message") or "Validada por la DIAN.")
        attempt.save()
    try:
        from apps.api_keys.webhook_service import dispatch_webhook_event

        dispatch_webhook_event(
            note.company,
            "note.validated",
            {
                "note_id": str(note.pk),
                "note_type": note.note_type,
                "fiscal_number": fiscal_number,
                "cude": cude,
                "total": str(note.total),
            },
        )
    except Exception:
        pass

    if locked.note_type == ElectronicNote.TYPE_CREDIT and locked.physical_return:
        try:
            confirm_note_inventory(locked, actor=actor)
        except Exception as exc:  # noqa: BLE001 - la nota sigue validada aunque falle inventario local
            ElectronicNote.objects.filter(pk=locked.pk).update(
                inventory_state=ElectronicNote.INVENTORY_FAILED,
                last_error=f"Validada DIAN; error al registrar devolución: {exc}"[:400],
                updated_at=timezone.now(),
            )
    try:
        from apps.receivables.services import apply_electronic_note_to_receivable

        apply_electronic_note_to_receivable(locked, actor=actor)
    except Exception as exc:
        from apps.receivables.models import ReceivableSyncIssue
        from apps.receivables.services import record_receivable_sync_issue

        ev_type = (
            ReceivableSyncIssue.EVENT_CREDIT_NOTE
            if locked.note_type == ElectronicNote.TYPE_CREDIT
            else ReceivableSyncIssue.EVENT_DEBIT_NOTE
        )
        record_receivable_sync_issue(
            company=locked.company,
            event_type=ev_type,
            source_key=f"note:{locked.id}",
            source_id=str(locked.id),
            source_number=locked.fiscal_number or locked.display_number,
            error=exc,
        )

    if not attempt.simulated:
        try:
            recover_note_documents(locked)
            auto_send_note_email(locked, actor=actor)
        except Exception:  # noqa: BLE001
            pass
    return locked


def _simulated_note_response(attempt: ElectronicNoteEmissionAttempt, note: ElectronicNote) -> dict:
    prefix = "NC" if note.note_type == ElectronicNote.TYPE_CREDIT else "ND"
    fiscal_number = note.fiscal_number or f"{prefix}{attempt.attempt_number:04d}"
    cude = uuid.uuid5(uuid.NAMESPACE_URL, f"sim-note:{note.id}:{attempt.attempt_number}").hex * 2
    return {
        "uuid": str(attempt.idempotency_key),
        "message": "Simulación local exitosa.",
        "XmlDocumentKey": cude[:96],
        "response": {
            "IsValid": "true",
            "StatusCode": "00",
            "StatusDescription": "Procesado Correctamente (Simulado).",
            "StatusMessage": f"Nota {fiscal_number} autorizada en modo simulador.",
            "XmlDocumentKey": cude[:96],
        },
        "fiscal_number": fiscal_number,
    }


def process_note_attempt(attempt_id, actor=None):
    attempt = ElectronicNoteEmissionAttempt.objects.select_related("note", "note__company").get(pk=attempt_id)
    note = attempt.note
    if attempt.status in (ElectronicNoteEmissionAttempt.STATUS_VALIDATED, ElectronicNoteEmissionAttempt.STATUS_REJECTED):
        return attempt

    prior_rejected = note.emission_attempts.filter(
        status=ElectronicNoteEmissionAttempt.STATUS_REJECTED
    ).exists()
    was_rejected = note.status == ElectronicNote.STATUS_REJECTED or prior_rejected

    attempt.status = ElectronicNoteEmissionAttempt.STATUS_SENDING
    attempt.save(update_fields=["status", "updated_at"])
    ElectronicNote.objects.filter(pk=note.pk).update(status=ElectronicNote.STATUS_SENDING, issued_at=note.issued_at or timezone.now(), updated_at=timezone.now())

    if attempt.simulated:
        sim_data = _simulated_note_response(attempt, note)
        note.fiscal_number = sim_data["fiscal_number"]
        note.save(update_fields=["fiscal_number"])
        _apply_note_accepted(note, attempt, sim_data, actor=actor)
        return attempt

    connection, link = _connection(note.company)
    if not connection or not connection.enabled:
        release_note_quota(note)
        attempt.status = ElectronicNoteEmissionAttempt.STATUS_FAILED
        attempt.message = "No hay conexión fiscal activa para el ambiente de la empresa."
        attempt.save(update_fields=["status", "message", "updated_at"])
        ElectronicNote.objects.filter(pk=note.pk).update(status=ElectronicNote.STATUS_REJECTED, last_error=attempt.message, updated_at=timezone.now())
        return attempt

    token = decrypt_secret(connection.encrypted_access_token)
    client_uuid = (link.matias_client_uuid if link else "") or ""

    is_retry_patch = bool(note.matias_uuid and was_rejected)
    base_path = "/auto-increment/credit-notes" if note.note_type == ElectronicNote.TYPE_CREDIT else "/auto-increment/debit-notes"
    endpoint = f"{base_path}/{note.matias_uuid}" if is_retry_patch else base_path
    method = "PATCH" if is_retry_patch else "POST"

    query = urlencode({"client_uuid": client_uuid}) if client_uuid else ""
    full_endpoint = f"{endpoint}?{query}" if query else endpoint

    try:
        res = matias_request(
            connection,
            full_endpoint,
            method=method,
            token=token,
            payload=attempt.request_payload,
            timeout=25,
        )
    except Exception:
        res = {
            "ok": False,
            "status_code": 0,
            "error_type": "EXCEPTION",
            "data": {},
            "error": "Fallo de comunicación con el proveedor.",
        }
    status_code = int(res.get("status_code") or 0)
    data = res.get("data") if isinstance(res.get("data"), dict) else {}

    # Soporte para DIAN Habilitación (SendTestSetAsync / ZipKey)
    if res.get("ok") and data.get("ZipKey") and not data.get("response"):
        zip_key = str(data["ZipKey"])
        attempt.zip_key = zip_key
        attempt.cude = str(data.get("XmlDocumentKey") or "")
        attempt.status = ElectronicNoteEmissionAttempt.STATUS_SENDING
        attempt.message = "Enviada al set de pruebas DIAN (ZipKey pendiente de verificación)."
        attempt.save(update_fields=["zip_key", "cude", "status", "message", "updated_at"])
        ElectronicNote.objects.filter(pk=note.pk).update(
            status=ElectronicNote.STATUS_PENDING, zip_key=zip_key, cude=attempt.cude, updated_at=timezone.now()
        )
        return reconcile_note_attempt(attempt.pk, actor=actor)

    from apps.dian.fiscal_engine import classify_matias_response

    classification, _code, extracted = classify_matias_response(res)
    parsed = extracted["primary"]
    msg = str(
        (extracted["fiscal"] or {}).get("StatusMessage")
        or parsed.get("message")
        or res.get("error")
        or ""
    )
    fiscal_status_code = ""
    if extracted["fiscal"] and extracted["fiscal"].get("StatusCode") is not None:
        fiscal_status_code = str(extracted["fiscal"].get("StatusCode")).strip()[:10]
    if classification == "accepted":
        _apply_note_accepted(note, attempt, parsed, actor=actor)
        if not attempt.simulated:
            from .contingency_monitor import FiscalHealthMonitor
            from .contingency_queue import ContingencyEngine
            from .models import FiscalServiceState

            FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_DIAN, note.company.environment)
            FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_MATIAS, note.company.environment)
            ContingencyEngine.mark_regularized_for_document(note=note)
        return attempt

    if classification == "rejected" or status_code == 422:
        release_note_quota(note)
        attempt.status = ElectronicNoteEmissionAttempt.STATUS_REJECTED
        attempt.matias_uuid = str(data.get("uuid") or attempt.matias_uuid or "")
        attempt.message = msg[:500]
        summary = data.get("response") or data
        if isinstance(summary, dict) and fiscal_status_code and "StatusCode" not in summary:
            summary = {**summary, "StatusCode": fiscal_status_code}
        attempt.response_summary = summary if isinstance(summary, dict) else {"raw": summary, "StatusCode": fiscal_status_code}
        attempt.save(update_fields=["status", "matias_uuid", "message", "response_summary", "updated_at"])
        ElectronicNote.objects.filter(pk=note.pk).update(
            status=ElectronicNote.STATUS_REJECTED,
            matias_uuid=attempt.matias_uuid,
            rejection_reason=msg[:500],
            last_error=msg[:500],
            updated_at=timezone.now(),
        )
        return attempt

    # Ambiguo / 409 / 500 / 503 / timeout -> conservar reserva y marcar incierta
    attempt.status = ElectronicNoteEmissionAttempt.STATUS_UNCERTAIN
    attempt.matias_uuid = str(data.get("uuid") or attempt.matias_uuid or "")
    attempt.message = msg[:500]
    uncertain_summary = dict(attempt.response_summary) if isinstance(attempt.response_summary, dict) else {}
    if isinstance(extracted["fiscal"], dict):
        uncertain_summary = {**uncertain_summary, **extracted["fiscal"]}
    if fiscal_status_code:
        uncertain_summary["StatusCode"] = fiscal_status_code
    attempt.response_summary = uncertain_summary
    if extracted.get("cufe") and not attempt.cude:
        attempt.cude = str(extracted["cufe"])[:128]
    attempt.save(update_fields=["status", "matias_uuid", "cude", "message", "response_summary", "updated_at"])
    ElectronicNote.objects.filter(pk=note.pk).update(
        status=ElectronicNote.STATUS_UNCERTAIN,
        matias_uuid=attempt.matias_uuid,
        last_error=msg[:500],
        updated_at=timezone.now(),
    )
    if not attempt.simulated:
        from .contingency_classifier import FiscalErrorClassifier
        from .contingency_queue import ContingencyEngine
        from .models import ContingencyQueueItem

        err_cls = FiscalErrorClassifier.classify(
            http_status=status_code if isinstance(status_code, int) and status_code > 0 else None,
            provider_code=_code,
            message=msg,
            is_timeout="timeout" in msg.lower(),
            is_network_error=status_code == 0,
            payload=parsed,
        )
        ContingencyEngine.enqueue_from_failure(
            company=note.company,
            environment=note.company.environment,
            document_kind=(
                ContingencyQueueItem.KIND_CREDIT_NOTE
                if note.note_type == ElectronicNote.TYPE_CREDIT
                else ContingencyQueueItem.KIND_DEBIT_NOTE
            ),
            note=note,
            attempt_id=str(attempt.pk),
            idempotency_key=str(attempt.idempotency_key),
            classification=err_cls,
            raw_error=msg,
            actor=actor,
        )
    return attempt


def _extract_attempt_status_code(attempt: ElectronicNoteEmissionAttempt | None) -> str:
    """Normaliza el código fiscal desde campos persistidos reales (`response_summary`)."""
    if attempt is None:
        return ""
    summary = attempt.response_summary if isinstance(attempt.response_summary, dict) else {}
    nested = summary.get("response") if isinstance(summary.get("response"), dict) else {}
    for container in (summary, nested):
        for key in ("StatusCode", "status_code"):
            val = container.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
    return ""


def reconcile_note_attempt(attempt_id, actor=None):
    attempt = ElectronicNoteEmissionAttempt.objects.select_related("note", "note__company").get(pk=attempt_id)
    note = attempt.note
    if attempt.simulated or note.status == ElectronicNote.STATUS_VALIDATED:
        return attempt

    connection, link = _connection(note.company)
    if not connection or not connection.enabled:
        return attempt
    token = decrypt_secret(connection.encrypted_access_token)
    client_uuid = (link.matias_client_uuid if link else "") or ""

    from apps.dian.fiscal_engine import query_matias_status

    status_code_saved = _extract_attempt_status_code(attempt)
    candidate_track_id = note.cude or attempt.cude
    q_res = query_matias_status(
        connection,
        token=token,
        client_uuid=client_uuid,
        lookup_uuid=note.matias_uuid or attempt.matias_uuid or str(note.client_uuid or note.id),
        track_id=candidate_track_id if status_code_saved == "98" and candidate_track_id else "",
        zip_key=note.zip_key or attempt.zip_key,
    )
    res = q_res["response"]
    classification = q_res["classification"]
    extracted = q_res["extracted"]
    parsed = extracted["primary"]
    data = extracted["raw"]
    msg = str(
        (extracted["fiscal"] or {}).get("StatusMessage")
        or parsed.get("message")
        or res.get("error")
        or ""
    )
    if classification == "accepted":
        _apply_note_accepted(note, attempt, parsed, actor=actor)
    elif classification == "rejected":
        release_note_quota(note)
        attempt.status = ElectronicNoteEmissionAttempt.STATUS_REJECTED
        attempt.message = msg[:500]
        attempt.save(update_fields=["status", "message", "updated_at"])
        ElectronicNote.objects.filter(pk=note.pk).update(
            status=ElectronicNote.STATUS_REJECTED, rejection_reason=msg[:500], last_error=msg[:500], updated_at=timezone.now()
        )
    return attempt


def check_note_absent_upstream(note: ElectronicNote, attempt: ElectronicNoteEmissionAttempt | None = None) -> dict:
    """Consulta el estado remoto de una nota incierta y confirma explícitamente si NO existe.

    Retorna dict con:
      - ``state``: ``"accepted" | "rejected" | "absent" | "uncertain"``
      - ``lookups``: lista de identificadores verificados
      - ``message``: detalle legible
    """
    from apps.dian.fiscal_engine import query_matias_status
    from .emission import _response_confirms_not_found

    if note.status == ElectronicNote.STATUS_VALIDATED:
        return {"state": "accepted", "lookups": [], "message": "La nota ya está validada."}
    if attempt and attempt.simulated:
        return {"state": "absent", "lookups": [str(note.client_uuid)], "message": "Simulación local."}

    connection, link = _connection(note.company)
    if not connection or not connection.enabled:
        return {"state": "uncertain", "lookups": [], "message": "No hay conexión fiscal activa para verificar el documento."}

    token = decrypt_secret(connection.encrypted_access_token)
    client_uuid = (link.matias_client_uuid if link else "") or ""
    lookups: list[str] = []
    for cand in (
        note.matias_uuid,
        attempt.matias_uuid if attempt else "",
        str(attempt.idempotency_key) if attempt and attempt.idempotency_key else "",
        str((attempt.request_payload or {}).get("uuid") or "") if attempt else "",
        str(note.client_uuid or ""),
        str(note.id),
    ):
        c = str(cand or "").strip()
        if c and c not in lookups:
            lookups.append(c)

    if not lookups:
        return {"state": "uncertain", "lookups": [], "message": "Sin identificadores para consultar."}

    zip_key = (note.zip_key or (attempt.zip_key if attempt else "")) or ""
    status_code_saved = _extract_attempt_status_code(attempt)
    candidate_track_id = (note.cude or (attempt.cude if attempt else "")) or ""
    track_id = candidate_track_id if status_code_saved == "98" and candidate_track_id else ""
    all_absent = True
    for idx, lookup in enumerate(lookups):
        use_track = track_id if idx == 0 else ""
        use_zip = zip_key if idx == 0 else ""
        q_res = query_matias_status(
            connection,
            token=token,
            client_uuid=client_uuid,
            lookup_uuid=lookup,
            track_id=use_track,
            zip_key=use_zip,
        )
        classification = q_res.get("classification")
        extracted = q_res.get("extracted") or {}
        parsed = extracted.get("primary") or {}
        res = q_res.get("response") or {}
        msg = str(
            (extracted.get("fiscal") or {}).get("StatusMessage")
            or parsed.get("message")
            or res.get("error")
            or ""
        )
        if classification == "accepted" and attempt:
            _apply_note_accepted(note, attempt, parsed)
            return {"state": "accepted", "lookups": lookups, "message": msg or "Validada en conciliación."}
        if classification == "rejected" and attempt:
            release_note_quota(note)
            attempt.status = ElectronicNoteEmissionAttempt.STATUS_REJECTED
            attempt.message = msg[:500]
            attempt.save(update_fields=["status", "message", "updated_at"])
            ElectronicNote.objects.filter(pk=note.pk).update(
                status=ElectronicNote.STATUS_REJECTED,
                rejection_reason=msg[:500],
                last_error=msg[:500],
                updated_at=timezone.now(),
            )
            return {"state": "rejected", "lookups": lookups, "message": msg or "Rechazada en conciliación."}
        used_uuid_lookup = not (idx == 0 and (use_zip or use_track))
        if not _response_confirms_not_found(res, used_uuid_lookup=used_uuid_lookup):
            all_absent = False
            break
        # Si la primera consulta fue por zip_key/track_id y devolvió no encontrado, validar también por UUID
        if not used_uuid_lookup:
            uuid_res = query_matias_status(
                connection,
                token=token,
                client_uuid=client_uuid,
                lookup_uuid=lookup,
            )
            if uuid_res.get("classification") == "accepted" and attempt:
                _apply_note_accepted(note, attempt, (uuid_res.get("extracted") or {}).get("primary") or {})
                return {"state": "accepted", "lookups": lookups, "message": "Validada en conciliación por UUID."}
            if uuid_res.get("classification") == "rejected" and attempt:
                uuid_msg = str(
                    ((uuid_res.get("extracted") or {}).get("fiscal") or {}).get("StatusMessage")
                    or ((uuid_res.get("extracted") or {}).get("primary") or {}).get("message")
                    or (uuid_res.get("response") or {}).get("error")
                    or ""
                )
                release_note_quota(note)
                attempt.status = ElectronicNoteEmissionAttempt.STATUS_REJECTED
                attempt.message = uuid_msg[:500]
                attempt.save(update_fields=["status", "message", "updated_at"])
                ElectronicNote.objects.filter(pk=note.pk).update(
                    status=ElectronicNote.STATUS_REJECTED,
                    rejection_reason=uuid_msg[:500],
                    last_error=uuid_msg[:500],
                    updated_at=timezone.now(),
                )
                return {"state": "rejected", "lookups": lookups, "message": uuid_msg or "Rechazada en conciliación."}
            if not _response_confirms_not_found(uuid_res.get("response"), used_uuid_lookup=True):
                all_absent = False
                break

    if all_absent:
        return {
            "state": "absent",
            "lookups": lookups,
            "message": f"Verificado en proveedor fiscal por identificador ({', '.join(lookups)}): no existe.",
        }
    return {"state": "uncertain", "lookups": lookups, "message": "Respuesta ambigua al consultar el proveedor fiscal."}


def start_note_emission(note: ElectronicNote, *, actor=None, simulate: bool = False):
    try:
        if note.source_invoice_id:
            assert_invoice_allows_electronic_note(
                note.source_invoice,
                note_type=note.note_type,
                adjustment_kind=note.adjustment_kind,
                refresh_remote=not simulate,
            )
    except NoteError as exc:
        raise FiscalError(str(exc), code=exc.code, status_code=exc.status_code) from exc

    if not simulate and not emission_enabled_for(note.company):
        raise FiscalError(
            "La emisión electrónica en este ambiente está deshabilitada en la configuración del servidor.",
            code="emission_disabled",
            status_code=403,
        )
    if not simulate and note.company.environment == "production":
        from apps.companies.dian_onboarding import evaluate_company_readiness

        readiness = evaluate_company_readiness(note.company)
        if not readiness["production_ready"]:
            raise FiscalError(
                "La empresa aún no está habilitada para emitir en producción: "
                + (" ".join(readiness["missing_requirements"][:2]) or "Completa la habilitación DIAN."),
                code="production_not_authorized",
                status_code=403,
            )
    res_info = {"resolution_number": "", "prefix": ""}
    if not simulate:
        res_info = resolve_note_resolution(note.company, note.note_type)
        if not res_info.get("resolution_number"):
            raise FiscalError(
                "No hay resolución activa para notas crédito/débito en este ambiente.",
                code="note_resolution_missing",
                status_code=422,
            )
    locked = reserve_note_quota(note)
    if not locked.prefix and res_info.get("prefix"):
        locked.prefix = res_info["prefix"]
        locked.save(update_fields=["prefix", "updated_at"])
    attempt_num = (locked.emission_attempts.order_by("-attempt_number").values_list("attempt_number", flat=True).first() or 0) + 1
    first_attempt = locked.emission_attempts.order_by("attempt_number").first()
    preserved_uuid = (
        ((first_attempt.request_payload or {}).get("uuid") or str(first_attempt.idempotency_key))
        if first_attempt
        else str(locked.id)
    )
    idem_key = uuid.uuid4()
    payload = build_note_matias_payload(
        locked,
        idempotency_key=preserved_uuid,
        resolution_number=res_info.get("resolution_number", ""),
    )
    attempt = ElectronicNoteEmissionAttempt.objects.create(
        company=locked.company,
        environment=locked.environment,
        note=locked,
        attempt_number=attempt_num,
        idempotency_key=idem_key,
        status=ElectronicNoteEmissionAttempt.STATUS_QUEUED,
        request_payload=payload,
        simulated=simulate,
        created_by=actor,
    )
    if getattr(settings, "CELERY_EAGER", False):
        process_note_attempt(attempt.pk, actor=actor)
    else:
        from .tasks import process_note_emission_attempt

        transaction.on_commit(lambda: process_note_emission_attempt.delay(str(attempt.pk)))
    return attempt
