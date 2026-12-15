from __future__ import annotations

from datetime import datetime
from typing import Any

from django.utils import timezone

from apps.radian.models import RadianDocument, RadianEvent

from .deadlines import add_colombian_business_days

VALID_CLAIM_CODES = {
    "01": "Documento con inconsistencias",
    "02": "Mercancía no entregada",
    "03": "Mercancía entregada parcialmente",
    "04": "Servicio no prestado",
}


def validate_event_preconditions(
    doc: RadianDocument,
    event_code: str,
    *,
    claim_code: str = "",
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Valida reglas DIAN/MATIAS antes de transmitir un evento RADIAN."""
    if not doc.is_credit_eligible or doc.payment_form == RadianDocument.PAYMENT_CASH:
        return False, "La DIAN solo admite eventos RADIAN sobre facturas electrónicas de venta a crédito."
    if doc.import_status == RadianDocument.IMPORT_SKIPPED:
        return False, doc.status_reason or "Este documento fue omitido y no admite eventos RADIAN."

    events = {e.event_code: e for e in doc.events.all()}
    existing = events.get(event_code)
    if existing and existing.status == RadianEvent.STATUS_ACCEPTED:
        return False, f"El evento {event_code} ya fue validado y aceptado por la DIAN."
    if existing and existing.status == RadianEvent.STATUS_PROCESSING:
        return False, f"El evento {event_code} ya se encuentra en procesamiento ante la DIAN."

    def is_accepted(code: str) -> bool:
        ev = events.get(code)
        return bool(ev and ev.status == RadianEvent.STATUS_ACCEPTED)

    ref_now = now or timezone.now()

    if event_code == RadianEvent.CODE_030:
        if doc.direction != RadianDocument.DIRECTION_RECEIVED:
            return False, "El acuse de recibo (030) corresponde al adquiriente."
        return True, ""

    if event_code == RadianEvent.CODE_032:
        if doc.direction != RadianDocument.DIRECTION_RECEIVED:
            return False, "El recibo del bien o servicio (032) corresponde al adquiriente."
        if not is_accepted(RadianEvent.CODE_030):
            return False, "Debes tener el evento 030 (Acuse de recibo) aceptado antes de enviar el 032."
        return True, ""

    if event_code == RadianEvent.CODE_031:
        if doc.direction != RadianDocument.DIRECTION_RECEIVED:
            return False, "El reclamo (031) corresponde al adquiriente."
        if not is_accepted(RadianEvent.CODE_030):
            return False, "Para emitir reclamo (031) debes tener aceptado al menos el evento 030 (Acuse de recibo)."
        if is_accepted(RadianEvent.CODE_033) or is_accepted(RadianEvent.CODE_034):
            return False, "La factura ya cuenta con aceptación (033/034) y no admite reclamo."
        if claim_code not in VALID_CLAIM_CODES:
            return False, "Debes indicar un código de reclamo válido (01, 02, 03 o 04)."
        ev_032 = events.get(RadianEvent.CODE_032)
        if ev_032 and ev_032.status == RadianEvent.STATUS_ACCEPTED:
            receipt_dt = ev_032.event_at or ev_032.updated_at or ev_032.created_at or ref_now
            deadline_dt = add_colombian_business_days(receipt_dt, 3)
            if ref_now > deadline_dt:
                return False, "Se venció el plazo legal de 3 días hábiles desde el recibo del bien (032) para reclamar."
        return True, ""

    if event_code == RadianEvent.CODE_033:
        if doc.direction != RadianDocument.DIRECTION_RECEIVED:
            return False, "La aceptación expresa (033) corresponde al adquiriente."
        if not is_accepted(RadianEvent.CODE_030) or not is_accepted(RadianEvent.CODE_032):
            return False, "Para aceptar expresamente (033) debes tener aceptados 030 y 032."
        if is_accepted(RadianEvent.CODE_031) or is_accepted(RadianEvent.CODE_034):
            return False, "El documento ya tiene un evento de cierre (031 o 034)."
        ev_032 = events[RadianEvent.CODE_032]
        receipt_dt = ev_032.event_at or ev_032.updated_at or ev_032.created_at or ref_now
        deadline_dt = add_colombian_business_days(receipt_dt, 3)
        if ref_now > deadline_dt:
            return False, "Superaste los 3 días hábiles desde el 032; corresponde evaluación de aceptación tácita (034)."
        return True, ""

    if event_code == RadianEvent.CODE_034:
        if doc.direction != RadianDocument.DIRECTION_ISSUED:
            return False, "La aceptación tácita (034) solo puede ser emitida por el emisor de la factura."
        if not is_accepted(RadianEvent.CODE_030) or not is_accepted(RadianEvent.CODE_032):
            return False, "La factura emitida debe tener eventos 030 y 032 aceptados por el adquiriente."
        if is_accepted(RadianEvent.CODE_031) or is_accepted(RadianEvent.CODE_033):
            return False, "El adquiriente ya registró reclamo (031) o aceptación expresa (033)."
        ev_032 = events[RadianEvent.CODE_032]
        receipt_dt = ev_032.event_at or ev_032.updated_at or ev_032.created_at or ref_now
        deadline_dt = add_colombian_business_days(receipt_dt, 3)
        if ref_now <= deadline_dt:
            return False, "Aún no han transcurrido más de 3 días hábiles colombianos desde el evento 032."
        return True, ""

    return False, f"Código de evento RADIAN no soportado: {event_code}."


def get_available_actions(doc: RadianDocument, *, now: datetime | None = None) -> dict[str, Any]:
    """Devuelve acciones habilitadas y motivos de bloqueo para la UI."""
    codes = (
        [RadianEvent.CODE_030, RadianEvent.CODE_032, RadianEvent.CODE_033, RadianEvent.CODE_031]
        if doc.direction == RadianDocument.DIRECTION_RECEIVED
        else [RadianEvent.CODE_034]
    )
    allowed: list[str] = []
    reasons: dict[str, str] = {}
    for code in codes:
        ok, msg = validate_event_preconditions(
            doc,
            code,
            claim_code="01" if code == RadianEvent.CODE_031 else "",
            now=now,
        )
        if ok:
            allowed.append(code)
        else:
            reasons[code] = msg
    return {"allowed": allowed, "blocked_reasons": reasons}
