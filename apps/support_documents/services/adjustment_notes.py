from __future__ import annotations

import hashlib
import uuid
from decimal import Decimal
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.dian.fiscal_engine import extract_matias_error_message, extract_matias_shipping_record
from apps.invoicing.emission import _response_confirms_not_found, emission_enabled_for
from apps.radian.services.matias_client import RadianIntegrationError, call_matias_radian
from apps.suppliers.models import SupplierProfile
from apps.support_documents.models import (
    SupportAdjustmentNote,
    SupportAdjustmentNoteEmissionAttempt,
    SupportAdjustmentNoteLine,
    SupportDocument,
)

from .calculations import q2
from .configuration import NA_TYPE_DOCUMENT_ID, get_or_create_ds_config, resolve_active_ds_resolution
from .emission import (
    SupportFiscalConflictError,
    _is_dian_accepted,
    assign_authentic_ds_number,
    is_support_record_simulated,
)
from .payloads import build_adjustment_note_payload


class AdjustmentNoteError(Exception):
    def __init__(self, message: str, *, code: str = "na_error", status_code: int = 400, config_url: str = ""):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.config_url = config_url


def compute_adjustable_balance(source_doc: SupportDocument) -> Decimal:
    """Calcula el saldo ajustable restante sin sumar notas rechazadas o borradores."""
    accepted_notes = source_doc.adjustment_notes.filter(status=SupportDocument.STATUS_VALIDATED)
    if accepted_notes.filter(correction_type=SupportAdjustmentNote.CORRECTION_FULL_CANCELLATION).exists():
        return Decimal("0.00")
    adjusted = sum((n.total_fiscal for n in accepted_notes), Decimal("0.00"))
    return max(Decimal("0.00"), q2(source_doc.total_fiscal - adjusted))


def create_adjustment_note_draft(
    *,
    company,
    source_document_id,
    data: dict[str, Any],
    user=None,
) -> SupportAdjustmentNote:
    source_doc = (
        SupportDocument.objects.select_related("supplier", "supplier__contact")
        .filter(id=source_document_id, company=company, environment=company.environment)
        .first()
    )
    if not source_doc:
        raise AdjustmentNoteError("Documento Soporte original no encontrado.", code="source_ds_not_found", status_code=404)
    if source_doc.status != SupportDocument.STATUS_VALIDATED or not source_doc.cuds:
        raise AdjustmentNoteError(
            "Solo se pueden crear Notas de Ajuste sobre un Documento Soporte validado ante la DIAN con CUDS.",
            code="source_ds_not_validated",
            status_code=400,
        )
    if is_support_record_simulated(source_doc):
        raise AdjustmentNoteError(
            "No se pueden crear Notas de Ajuste sobre un Documento Soporte simulado.",
            code="source_ds_simulated",
            status_code=400,
        )
    if not str(source_doc.fiscal_number or "").strip():
        raise AdjustmentNoteError(
            "El Documento Soporte origen no tiene folio fiscal auténtico asignado. Concilia primero su numeración.",
            code="source_ds_missing_fiscal_number",
            status_code=409,
        )
    if source_doc.commercial_status == SupportDocument.COMMERCIAL_CANCELLED:
        raise AdjustmentNoteError(
            "Este Documento Soporte ya fue anulado mediante Nota de Ajuste; no admite más ajustes.",
            code="source_ds_already_cancelled",
            status_code=409,
        )

    correction_type = str(data.get("correction_type") or SupportAdjustmentNote.CORRECTION_FULL_CANCELLATION)
    available = compute_adjustable_balance(source_doc)
    if available <= Decimal("0.00"):
        raise AdjustmentNoteError("No hay saldo disponible para ajustar en este Documento Soporte.", code="no_balance", status_code=409)

    lines_in = data.get("lines") or []
    if correction_type in {SupportAdjustmentNote.CORRECTION_FULL_CANCELLATION, SupportAdjustmentNote.CORRECTION_SUPPLIER} and not lines_in:
        lines_in = [
            {
                "source_line_id": str(l.id),
                "code": l.code,
                "description": l.description,
                "quantity": str(l.quantity),
                "unit_price": str(l.unit_price),
                "tax_amount": str(l.tax_amount),
                "retention_amount": str(l.retention_amount),
                "operation_date": l.operation_date.isoformat(),
            }
            for l in source_doc.lines.all()
        ]

    if not lines_in:
        raise AdjustmentNoteError("Agrega al menos una línea para la Nota de Ajuste.", code="lines_required", status_code=400)

    subtotal = Decimal("0.00")
    tax_total = Decimal("0.00")
    ret_total = Decimal("0.00")
    prepared = []
    for l in lines_in:
        qty = Decimal(str(l.get("quantity") or "1"))
        price = Decimal(str(l.get("unit_price") or "0"))
        ext = q2(qty * price)
        if l.get("tax_amount") is not None:
            t_amt = q2(l.get("tax_amount") or "0")
        elif l.get("tax_percent") is not None:
            t_amt = q2(ext * Decimal(str(l.get("tax_percent") or "0")) / Decimal("100"))
        else:
            t_amt = Decimal("0.00")
        r_amt = q2(l.get("retention_amount") or "0")
        subtotal += ext
        tax_total += t_amt
        ret_total += r_amt
        prepared.append(
            {
                "source_line_id": l.get("source_line_id") or None,
                "code": str(l.get("code") or "NA-ITEM"),
                "description": str(l.get("description") or "").strip(),
                "quantity": qty,
                "unit_price": price,
                "line_extension_amount": ext,
                "tax_amount": t_amt,
                "retention_amount": r_amt,
                "operation_date": l.get("operation_date") or source_doc.operation_date,
            }
        )

    total_fiscal = q2(subtotal + tax_total)
    if total_fiscal > available:
        raise AdjustmentNoteError(
            f"El valor de la Nota de Ajuste ($ {total_fiscal:,.2f}) supera el saldo ajustable ($ {available:,.2f}).",
            code="adjustment_exceeds_balance",
            status_code=400,
        )

    cfg = get_or_create_ds_config(company)
    op_type_id = 10 if source_doc.supplier.tax_residence == SupplierProfile.RESIDENCE_NON_RESIDENT else 1

    with transaction.atomic():
        note = SupportAdjustmentNote.objects.create(
            company=company,
            environment=company.environment,
            source_document=source_doc,
            source_snapshot={
                "fiscal_number": source_doc.fiscal_number,
                "cuds": source_doc.cuds,
                "supplier_name": source_doc.supplier.contact.company_name,
                "total_fiscal": str(source_doc.total_fiscal),
            },
            correction_type=correction_type,
            discrepancy_response_id=str(data.get("discrepancy_response_id") or "11"),
            discrepancy_description=str(data.get("discrepancy_description") or "Ajuste al Documento Soporte").strip(),
            operation_type_id=op_type_id,
            prefix=cfg.na_prefix or "NAS",
            internal_reference=f"INT-NAS-{uuid.uuid4().hex[:8].upper()}",
            subtotal_amount=q2(subtotal),
            tax_total=q2(tax_total),
            retention_total=q2(ret_total),
            total_fiscal=total_fiscal,
            notes=str(data.get("notes") or ""),
            created_by=user,
        )
        for item in prepared:
            SupportAdjustmentNoteLine.objects.create(note=note, **item)
    return note


def update_adjustment_note_draft(note: SupportAdjustmentNote, *, data: dict[str, Any]) -> SupportAdjustmentNote:
    """Permite corregir una Nota de Ajuste en borrador o rechazada sin clonarla ni perder su UUID."""
    if note.status not in {SupportDocument.STATUS_DRAFT, SupportDocument.STATUS_REJECTED}:
        raise AdjustmentNoteError(
            "Solo se pueden editar Notas de Ajuste en borrador o rechazadas.",
            code="na_immutable",
            status_code=409,
        )
    source_doc = note.source_document
    available = compute_adjustable_balance(source_doc)
    correction_type = str(data.get("correction_type") or note.correction_type)
    discrepancy_id = str(data.get("discrepancy_response_id") or note.discrepancy_response_id or "11")
    discrepancy_desc = str(data.get("discrepancy_description") or note.discrepancy_description or "").strip()
    if not discrepancy_desc:
        raise AdjustmentNoteError("El motivo de la Nota de Ajuste es obligatorio.", code="description_required", status_code=400)

    lines_in = data.get("lines")
    with transaction.atomic():
        locked = SupportAdjustmentNote.objects.select_for_update().get(pk=note.pk)
        if lines_in:
            subtotal = Decimal("0.00")
            tax_total = Decimal("0.00")
            ret_total = Decimal("0.00")
            prepared = []
            for l in lines_in:
                qty = Decimal(str(l.get("quantity") or "1"))
                price = Decimal(str(l.get("unit_price") or "0"))
                ext = q2(qty * price)
                if l.get("tax_amount") is not None:
                    t_amt = q2(l.get("tax_amount") or "0")
                elif l.get("tax_percent") is not None:
                    t_amt = q2(ext * Decimal(str(l.get("tax_percent") or "0")) / Decimal("100"))
                else:
                    t_amt = Decimal("0.00")
                r_amt = q2(l.get("retention_amount") or "0")
                subtotal += ext
                tax_total += t_amt
                ret_total += r_amt
                prepared.append(
                    {
                        "source_line_id": l.get("source_line_id") or None,
                        "code": str(l.get("code") or "NA-ITEM"),
                        "description": str(l.get("description") or "").strip(),
                        "quantity": qty,
                        "unit_price": price,
                        "line_extension_amount": ext,
                        "tax_amount": t_amt,
                        "retention_amount": r_amt,
                        "operation_date": l.get("operation_date") or source_doc.operation_date,
                    }
                )
            total_fiscal = q2(subtotal + tax_total)
            if total_fiscal > available:
                raise AdjustmentNoteError(
                    f"El valor de la Nota de Ajuste ($ {total_fiscal:,.2f}) supera el saldo ajustable ($ {available:,.2f}).",
                    code="adjustment_exceeds_balance",
                    status_code=400,
                )
            locked.subtotal_amount = q2(subtotal)
            locked.tax_total = q2(tax_total)
            locked.retention_total = q2(ret_total)
            locked.total_fiscal = total_fiscal
            locked.lines.all().delete()
            for item in prepared:
                SupportAdjustmentNoteLine.objects.create(note=locked, **item)

        locked.correction_type = correction_type
        locked.discrepancy_response_id = discrepancy_id
        locked.discrepancy_description = discrepancy_desc
        if "notes" in data:
            locked.notes = str(data.get("notes") or "")
        locked.save()
        return locked


def emit_adjustment_note(note: SupportAdjustmentNote, *, user=None, simulate: bool = False) -> SupportAdjustmentNote:
    if not simulate and not emission_enabled_for(note.company):
        raise AdjustmentNoteError("La emisión electrónica en este ambiente está deshabilitada.", code="emission_disabled", status_code=403)

    # Pre-validación estricta de resolución activa para Nota de Ajuste (tipo 15; sin fallback a DS tipo 11).
    resolved_res: dict[str, Any] = {"resolution_number": "", "prefix": note.prefix or "NAS"}
    if not simulate and note.status not in {
        SupportDocument.STATUS_VALIDATED,
        SupportDocument.STATUS_PROCESSING,
        SupportDocument.STATUS_VERIFYING,
    }:
        resolved_res = resolve_active_ds_resolution(note.company, NA_TYPE_DOCUMENT_ID)
        if not resolved_res.get("resolution_number"):
            raise AdjustmentNoteError(
                "No existe una resolución fiscal activa para Notas de Ajuste (tipo 15) en esta empresa y ambiente. "
                "No se puede usar la resolución de Documento Soporte (tipo 11). "
                "Sincroniza o configura la resolución en Configuración → Documento Soporte.",
                code="na_resolution_missing",
                status_code=409,
                config_url="/app/configuracion?tab=dian",
            )

    with transaction.atomic():
        locked = SupportAdjustmentNote.objects.select_for_update().select_related("source_document").get(pk=note.pk)
        if locked.status in {
            SupportDocument.STATUS_VALIDATED,
            SupportDocument.STATUS_PROCESSING,
            SupportDocument.STATUS_VERIFYING,
        }:
            raise AdjustmentNoteError("La Nota de Ajuste ya fue validada, está en proceso o verificando.", code="already_processed", status_code=409)

        last_attempt = locked.attempts.order_by("-attempt_number", "-created_at").first()
        if not simulate and not locked.remote_uuid and last_attempt and last_attempt.status == "uncertain":
            raise AdjustmentNoteError(
                "El intento anterior quedó incierto sin UUID remoto confirmado. Concilia el estado antes de reintentar.",
                code="na_requires_reconciliation",
                status_code=409,
            )

        is_patch_retry = bool(locked.status == SupportDocument.STATUS_REJECTED and locked.remote_uuid)
        attempt_num = (last_attempt.attempt_number + 1) if last_attempt else 1
        idem_key = uuid.uuid4()
        if not simulate:
            src = locked.source_document
            if is_support_record_simulated(src):
                raise AdjustmentNoteError(
                    "No se puede emitir una Nota de Ajuste real sobre un Documento Soporte simulado.",
                    code="source_ds_simulated",
                    status_code=400,
                )
            if not str(src.fiscal_number or "").strip() or not str(src.cuds or "").strip():
                raise AdjustmentNoteError(
                    "El Documento Soporte origen no tiene folio fiscal auténtico o CUDS confirmado. Concilia antes de emitir la Nota de Ajuste.",
                    code="source_ds_missing_fiscal_number",
                    status_code=409,
                )
            locked.prefix = str(resolved_res.get("prefix") or locked.prefix or "NAS").strip()
        payload = build_adjustment_note_payload(
            locked,
            resolution_number=str(resolved_res.get("resolution_number") or "").strip(),
            idempotency_key=str(locked.document_uuid),
        )
        locked.status = SupportDocument.STATUS_PROCESSING
        locked.last_error = ""
        locked.save(update_fields=["prefix", "status", "last_error", "updated_at"])

        attempt = SupportAdjustmentNoteEmissionAttempt.objects.create(
            note=locked,
            attempt_number=attempt_num,
            idempotency_key=idem_key,
            status="sending",
            request_payload=payload,
            simulated=simulate,
        )

    if simulate:
        sim_cuds = hashlib.sha384(f"SIM-NA-{locked.id}".encode("utf-8")).hexdigest()
        with transaction.atomic():
            n = SupportAdjustmentNote.objects.select_for_update().get(pk=locked.pk)
            src = SupportDocument.objects.select_for_update().get(pk=n.source_document_id)
            folio_info = assign_authentic_ds_number(SupportAdjustmentNote, n, {}, "NAS", simulated=True)
            sim_num = folio_info["fiscal_number"]
            n.status = SupportDocument.STATUS_VALIDATED
            n.is_simulated = True
            n.cuds = sim_cuds
            n.remote_uuid = str(n.document_uuid)
            n.save()
            if n.correction_type in {
                SupportAdjustmentNote.CORRECTION_FULL_CANCELLATION,
                SupportAdjustmentNote.CORRECTION_SUPPLIER,
            }:
                src.commercial_status = SupportDocument.COMMERCIAL_CANCELLED
            else:
                src.commercial_status = SupportDocument.COMMERCIAL_ADJUSTED
            src.save(update_fields=["commercial_status", "updated_at"])
            attempt.status = "accepted"
            attempt.http_status = 200
            attempt.response_payload = {"uuid": str(n.document_uuid), "XmlDocumentKey": sim_cuds, "document_number": sim_num}
            attempt.save()
            from apps.support_documents.services.documents import persist_support_response_files
            persist_support_response_files(n, {"uuid": str(n.document_uuid), "XmlDocumentKey": sim_cuds, "document_number": sim_num})
            return n

    endpoint = (
        f"/auto-increment/adjustment-notes/{locked.remote_uuid}"
        if is_patch_retry
        else "/auto-increment/adjustment-notes"
    )
    method = "PATCH" if is_patch_retry else "POST"
    try:
        res = call_matias_radian(locked.company, endpoint, method=method, payload=payload, timeout=45)
        data = res.get("data") or {}
        extracted = extract_matias_shipping_record(data)
        accepted, dian_code, dian_msg = _is_dian_accepted(data)
        conflict_exc: SupportFiscalConflictError | None = None
        with transaction.atomic():
            n = SupportAdjustmentNote.objects.select_for_update().get(pk=locked.pk)
            src = SupportDocument.objects.select_for_update().get(pk=n.source_document_id)
            n.remote_uuid = str(extracted.get("shipping_history_uuid") or data.get("uuid") or n.remote_uuid or "")
            if accepted:
                n.cuds = str(extracted.get("cufe") or data.get("XmlDocumentKey") or n.cuds or "")
                try:
                    assign_authentic_ds_number(SupportAdjustmentNote, n, data, "NAS", simulated=False)
                except SupportFiscalConflictError as exc:
                    conflict_exc = exc
                    n.status = SupportDocument.STATUS_REQUIRES_ATTENTION
                    n.last_error = str(exc)
                    attempt.status = "conflict"
                    attempt.error_code = exc.code
                    attempt.error_message = str(exc)
                else:
                    n.status = SupportDocument.STATUS_VALIDATED
                    n.is_simulated = False
                    if not n.fiscal_number:
                        n.last_error = (
                            "Nota de Ajuste validada ante DIAN sin folio fiscal en la respuesta; ejecuta conciliación."
                        )
                        attempt.error_code = "MISSING_FISCAL_NUMBER"
                        attempt.error_message = n.last_error
                    else:
                        n.last_error = ""
                    if n.correction_type in {
                        SupportAdjustmentNote.CORRECTION_FULL_CANCELLATION,
                        SupportAdjustmentNote.CORRECTION_SUPPLIER,
                    }:
                        src.commercial_status = SupportDocument.COMMERCIAL_CANCELLED
                    else:
                        src.commercial_status = SupportDocument.COMMERCIAL_ADJUSTED
                    src.save(update_fields=["commercial_status", "updated_at"])
                    attempt.status = "accepted"
            else:
                n.status = SupportDocument.STATUS_REJECTED
                n.last_error = dian_msg or "Nota de Ajuste rechazada por la DIAN."
                attempt.status = "rejected"
                attempt.error_code = dian_code or "DIAN_REJECTED"
                attempt.error_message = n.last_error
            n.save()
            attempt.http_status = res.get("status_code")
            attempt.response_payload = data
            attempt.save()
            if accepted and conflict_exc is None:
                from apps.support_documents.services.documents import persist_support_response_files
                persist_support_response_files(n, data)
            if conflict_exc is None:
                return n
        raise AdjustmentNoteError(str(conflict_exc), code=conflict_exc.code, status_code=409) from conflict_exc
    except RadianIntegrationError as exc:
        with transaction.atomic():
            n = SupportAdjustmentNote.objects.select_for_update().get(pk=locked.pk)
            exc_extracted = extract_matias_shipping_record(exc.payload) if isinstance(exc.payload, dict) else {}
            exc_uuid = str(exc_extracted.get("shipping_history_uuid") or (exc.payload.get("uuid") if isinstance(exc.payload, dict) else "") or "")
            if exc_uuid and not n.remote_uuid:
                n.remote_uuid = exc_uuid
            n.status = SupportDocument.STATUS_VERIFYING if exc.status_code in {0, 409, 500, 502, 503, 504} else SupportDocument.STATUS_REJECTED
            n.last_error = exc.message
            n.save(update_fields=["remote_uuid", "status", "last_error", "updated_at"])
            attempt.http_status = exc.status_code or None
            attempt.status = "uncertain" if n.status == SupportDocument.STATUS_VERIFYING else "rejected"
            attempt.error_code = exc.error_code or f"HTTP_{exc.status_code}"
            attempt.error_message = exc.message
            attempt.response_payload = exc.payload
            attempt.save()
        raise AdjustmentNoteError(exc.message, code=exc.error_code or "na_matias_error", status_code=exc.status_code or 503) from exc


def reconcile_adjustment_note(note: SupportAdjustmentNote) -> SupportAdjustmentNote:
    """Consulta estado en el servicio fiscal antes de reintentar una Nota de Ajuste incierta."""
    from apps.dian.matias_service import decrypt_secret
    from apps.dian.fiscal_engine import query_matias_status
    from apps.radian.services.matias_client import resolve_matias_context
    from apps.support_documents.services.documents import persist_support_response_files

    if note.status == SupportDocument.STATUS_VALIDATED:
        return note

    conn, link = resolve_matias_context(note.company)
    token = decrypt_secret(conn.encrypted_access_token)
    lookup_uuid = note.remote_uuid or str(note.document_uuid)
    q_res = query_matias_status(
        conn,
        token=token,
        client_uuid=(link.matias_client_uuid if link else "") or "",
        lookup_uuid=lookup_uuid,
        track_id=note.cuds if note.cuds else "",
    )
    classification = q_res["classification"]
    extracted = q_res["extracted"]
    data = extracted.get("raw") or extracted.get("primary") or {}
    last_att = note.attempts.order_by("-attempt_number", "-created_at").first()

    if classification == "accepted":
        conflict_exc: SupportFiscalConflictError | None = None
        with transaction.atomic():
            n = SupportAdjustmentNote.objects.select_for_update().get(pk=note.pk)
            if n.status == SupportDocument.STATUS_VALIDATED:
                return n
            src = SupportDocument.objects.select_for_update().get(pk=n.source_document_id)
            n.remote_uuid = extracted["shipping_history_uuid"] or n.remote_uuid
            n.cuds = extracted["cufe"] or n.cuds
            try:
                assign_authentic_ds_number(SupportAdjustmentNote, n, data, "NAS", simulated=False)
            except SupportFiscalConflictError as exc:
                conflict_exc = exc
                n.status = SupportDocument.STATUS_REQUIRES_ATTENTION
                n.last_error = str(exc)
                n.save(update_fields=["status", "remote_uuid", "cuds", "last_error", "updated_at"])
                if last_att and not last_att.simulated and last_att.status in {"uncertain", "sending"}:
                    last_att.status = "conflict"
                    last_att.error_code = exc.code
                    last_att.error_message = str(exc)
                    last_att.response_payload = data
                    last_att.save(update_fields=["status", "error_code", "error_message", "response_payload"])
            else:
                n.status = SupportDocument.STATUS_VALIDATED
                n.is_simulated = False
                n.last_error = (
                    ""
                    if n.fiscal_number
                    else "Nota de Ajuste validada ante DIAN sin folio fiscal en la respuesta; ejecuta conciliación."
                )
                n.save(
                    update_fields=[
                        "status",
                        "is_simulated",
                        "remote_uuid",
                        "cuds",
                        "prefix",
                        "document_number",
                        "fiscal_number",
                        "real_folio_key",
                        "real_cuds_key",
                        "last_error",
                        "updated_at",
                    ]
                )
                if n.correction_type in {
                    SupportAdjustmentNote.CORRECTION_FULL_CANCELLATION,
                    SupportAdjustmentNote.CORRECTION_SUPPLIER,
                }:
                    src.commercial_status = SupportDocument.COMMERCIAL_CANCELLED
                else:
                    src.commercial_status = SupportDocument.COMMERCIAL_ADJUSTED
                src.save(update_fields=["commercial_status", "updated_at"])
                if last_att and not last_att.simulated and last_att.status in {"uncertain", "sending"}:
                    last_att.status = "accepted"
                    last_att.response_payload = data
                    last_att.save(update_fields=["status", "response_payload"])
        if conflict_exc is not None:
            raise AdjustmentNoteError(str(conflict_exc), code=conflict_exc.code, status_code=409) from conflict_exc
        persist_support_response_files(n, data)
        return n

    if classification == "rejected":
        dian_msg = extract_matias_error_message(extracted, response=q_res.get("response"), default="Nota de Ajuste rechazada.")
        with transaction.atomic():
            n = SupportAdjustmentNote.objects.select_for_update().get(pk=note.pk)
            n.status = SupportDocument.STATUS_REJECTED
            n.remote_uuid = extracted["shipping_history_uuid"] or n.remote_uuid
            n.last_error = dian_msg
            n.save(update_fields=["status", "remote_uuid", "last_error", "updated_at"])
            if last_att and not last_att.simulated and last_att.status in {"uncertain", "sending"}:
                last_att.status = "rejected"
                last_att.error_message = dian_msg
                last_att.save(update_fields=["status", "error_message"])
        return n

    used_uuid_lookup = not bool(note.cuds)
    if (
        note.status == SupportDocument.STATUS_VERIFYING
        and _response_confirms_not_found(q_res.get("response"), used_uuid_lookup=used_uuid_lookup)
    ):
        with transaction.atomic():
            n = SupportAdjustmentNote.objects.select_for_update().get(pk=note.pk)
            if last_att and not last_att.simulated and last_att.status in {"uncertain", "sending"}:
                last_att.status = "rejected"
                last_att.error_message = "Verificado en el servicio fiscal: la nota no existe. Habilitada para corrección y reintento."
                last_att.save(update_fields=["status", "error_message"])
            n.status = SupportDocument.STATUS_REJECTED
            n.remote_uuid = ""
            n.last_error = "No existe registro en el servicio fiscal; puedes corregir y reintentar esta misma nota."
            n.save(update_fields=["status", "remote_uuid", "last_error", "updated_at"])
        return n

    return note
