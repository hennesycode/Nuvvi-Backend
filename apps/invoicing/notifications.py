"""Envío de facturas por correo mediante MATIAS y registro de entregas."""
from __future__ import annotations

import json
import re
from urllib.parse import quote, urlencode

from django.db import transaction
from django.utils import timezone

from .documents import DocumentError, _context, _json_or_none, _raw_request, _track_ids, _latest_attempt
from .models import InvoiceEmailDelivery, SalesInvoice

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_recipients(value) -> list[str]:
    if isinstance(value, str):
        items = re.split(r"[,;\s]+", value)
    elif isinstance(value, (list, tuple)):
        items = [str(item) for item in value]
    else:
        items = []
    result, seen = [], set()
    for item in items:
        email = item.strip().lower()
        if not email:
            continue
        if not EMAIL_RE.match(email):
            raise DocumentError(f"Correo inválido: {email}", code="invalid_email")
        if email not in seen:
            seen.add(email)
            result.append(email)
    if not result:
        raise DocumentError("Indica al menos un correo autorizado.", code="email_required")
    if len(result) > 10:
        raise DocumentError("Máximo 10 destinatarios por envío.", code="too_many_recipients")
    return result


def mask_email(email: str) -> str:
    local, _, domain = str(email).partition("@")
    if not domain:
        return "***"
    visible = local[:2]
    return f"{visible}{'*' * max(len(local) - 2, 1)}@{domain}"


def create_delivery(invoice, recipients, *, actor=None, force=False):
    invoice = SalesInvoice.objects.select_related("company").get(pk=invoice.pk)
    if invoice.status != SalesInvoice.STATUS_VALIDATED:
        raise DocumentError("Solo se envían por correo facturas validadas.", code="invoice_not_validated")
    with transaction.atomic():
        locked = SalesInvoice.objects.select_for_update().get(pk=invoice.pk)
        recent = (
            locked.email_deliveries.filter(status__in=[
                InvoiceEmailDelivery.STATUS_PENDING,
                InvoiceEmailDelivery.STATUS_REQUESTED,
                InvoiceEmailDelivery.STATUS_SENT,
            ])
            .order_by("-created_at")
            .first()
        )
        if recent and not force and set(recent.recipients or []) == set(recipients) and (timezone.now() - recent.created_at).total_seconds() < 120:
            return recent, False
        attempt = (locked.email_deliveries.order_by("-attempt").values_list("attempt", flat=True).first() or 0) + 1
        delivery = InvoiceEmailDelivery.objects.create(
            company=locked.company,
            environment=locked.environment,
            invoice=locked,
            recipients=recipients,
            attempt=attempt,
            status=InvoiceEmailDelivery.STATUS_PENDING,
            created_by=actor,
        )
    return delivery, True


def _provider_send(invoice, recipients):
    connection, _link, token = _context(invoice.company)
    attempt = _latest_attempt(invoice)
    track_ids = _track_ids(invoice, attempt)
    if not track_ids:
        raise DocumentError("La factura no tiene identificador fiscal para enviar.", code="track_id_missing")
    track_id = track_ids[0]
    last_error = ""
    for email in recipients:
        response = _raw_request(
            connection,
            f"/documents/sendmail/{quote(track_id, safe='')}",
            method="POST",
            token=token,
            body=json.dumps({"email": email}),
        )
        data = _json_or_none(response) or {}
        if not response.get("ok"):
            status_code = response.get("status_code")
            if status_code in (401, 403):
                last_error = "MATIAS rechazó las credenciales del ambiente. Revisa la conexión."
            else:
                last_error = str(data.get("message") or response.get("error") or f"HTTP {status_code}")[:500]
            if status_code in (0, 408, 500, 502, 503, 504):
                return InvoiceEmailDelivery.STATUS_UNCERTAIN, track_id, last_error
            return InvoiceEmailDelivery.STATUS_FAILED, track_id, last_error
        if isinstance(data, dict) and data.get("success") is False:
            last_error = str(data.get("message") or "MATIAS no confirmó el envío.")[:500]
            return InvoiceEmailDelivery.STATUS_FAILED, track_id, last_error
    return InvoiceEmailDelivery.STATUS_SENT, track_id, ""


def send_delivery(delivery_id):
    delivery = InvoiceEmailDelivery.objects.select_related("invoice", "invoice__company").get(pk=delivery_id)
    if delivery.status in (InvoiceEmailDelivery.STATUS_SENT,):
        return delivery
    if delivery.status == InvoiceEmailDelivery.STATUS_UNCERTAIN:
        return delivery
    InvoiceEmailDelivery.objects.filter(pk=delivery.pk).update(
        status=InvoiceEmailDelivery.STATUS_REQUESTED, updated_at=timezone.now()
    )
    try:
        status, provider_id, error = _provider_send(delivery.invoice, delivery.recipients or [])
    except Exception as exc:  # noqa: BLE001
        status, provider_id, error = InvoiceEmailDelivery.STATUS_UNCERTAIN, "", str(exc)[:500]
    result = "Envío aceptado por el proveedor." if status == InvoiceEmailDelivery.STATUS_SENT else error
    InvoiceEmailDelivery.objects.filter(pk=delivery.pk).update(
        status=status,
        provider_id=str(provider_id or "")[:160],
        result=result,
        error=error,
        updated_at=timezone.now(),
    )
    return InvoiceEmailDelivery.objects.get(pk=delivery.pk)


def serialize_delivery(delivery, *, mask=True):
    recipients = delivery.recipients or []
    return {
        "id": str(delivery.pk),
        "attempt": delivery.attempt,
        "status": delivery.status,
        "status_label": delivery.get_status_display(),
        "recipients": [mask_email(item) for item in recipients] if mask else recipients,
        "result": delivery.result,
        "error": delivery.error,
        "provider_id": delivery.provider_id,
        "created_at": delivery.created_at,
        "updated_at": delivery.updated_at,
    }


def serialize_deliveries(invoice):
    return [serialize_delivery(item) for item in invoice.email_deliveries.order_by("-created_at")[:50]]
