"""Envío de facturas por correo propio (Brevo/SMTP) con adjuntos DIAN y registro de entregas."""
from __future__ import annotations

import re

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .document_storage import get_document_storage
from .documents import (
    DocumentError,
    _latest_attempt,
    build_invoice_dian_zip,
    dian_document_filename,
    latest_document,
    recover_invoice_documents,
)
from .email_providers import (
    EmailAttachment,
    EmailMessagePayload,
    EmailProviderError,
    get_email_provider,
)
from .email_templates import build_invoice_email_content, build_invoice_email_subject
from .models import InvoiceDocument, InvoiceEmailDelivery, SalesInvoice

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


def _collect_invoice_attachments(invoice) -> list[EmailAttachment]:
    attempt = _latest_attempt(invoice)
    if attempt and attempt.simulated:
        return []
    pdf_doc = latest_document(invoice, InvoiceDocument.TYPE_PDF)
    attached_doc = latest_document(invoice, InvoiceDocument.TYPE_ATTACHED_DOCUMENT)
    xml_doc = latest_document(invoice, InvoiceDocument.TYPE_XML)
    if not pdf_doc or (not attached_doc and not xml_doc):
        try:
            recover_invoice_documents(invoice)
        except Exception:  # noqa: BLE001 - best-effort antes de adjuntar
            pass
        pdf_doc = pdf_doc or latest_document(invoice, InvoiceDocument.TYPE_PDF)
        attached_doc = attached_doc or latest_document(invoice, InvoiceDocument.TYPE_ATTACHED_DOCUMENT)
        xml_doc = xml_doc or latest_document(invoice, InvoiceDocument.TYPE_XML)

    storage = get_document_storage()
    zip_doc = latest_document(invoice, InvoiceDocument.TYPE_ZIP) or build_invoice_dian_zip(invoice)
    if zip_doc and zip_doc.storage_key:
        try:
            zip_bytes = storage.get(zip_doc.storage_key)
        except Exception:  # noqa: BLE001
            zip_bytes = b""
        if zip_bytes:
            return [
                EmailAttachment(
                    filename=zip_doc.name or dian_document_filename(invoice, InvoiceDocument.TYPE_ZIP),
                    content=zip_bytes,
                    mime_type="application/zip",
                )
            ]

    attachments: list[EmailAttachment] = []
    candidates = [
        (pdf_doc, "pdf", dian_document_filename(invoice, InvoiceDocument.TYPE_PDF)),
    ]
    if attached_doc:
        candidates.append((attached_doc, "zip", dian_document_filename(invoice, InvoiceDocument.TYPE_ATTACHED_DOCUMENT)))
    if xml_doc and (not attached_doc or xml_doc.sha256 != attached_doc.sha256):
        candidates.append((xml_doc, "xml", dian_document_filename(invoice, InvoiceDocument.TYPE_XML)))

    for doc, fallback_ext, base_name in candidates:
        if not doc or not doc.storage_key:
            continue
        try:
            content = storage.get(doc.storage_key)
        except Exception:  # noqa: BLE001
            continue
        if not content:
            continue
        ext = fallback_ext
        if doc.mime_type == "application/xml" or content.lstrip().startswith(b"<"):
            ext = "xml"
        elif content.startswith(b"PK"):
            ext = "zip"
        elif content.startswith(b"%PDF"):
            ext = "pdf"
        filename = base_name if base_name.endswith(f".{ext}") else f"{base_name}.{ext}"
        attachments.append(
            EmailAttachment(
                filename=filename,
                content=content,
                mime_type=doc.mime_type or "application/octet-stream",
            )
        )
    return attachments


def _provider_send(invoice, recipients):
    attachments = _collect_invoice_attachments(invoice)
    subject = build_invoice_email_subject(invoice)
    html_body, text_body = build_invoice_email_content(
        invoice,
        attachment_names=tuple(item.filename for item in attachments),
    )
    from_email = str(getattr(settings, "EMAIL_FROM_ADDRESS", "") or "").strip()
    from_name = str(getattr(settings, "EMAIL_FROM_NAME", "") or invoice.company.legal_name or "NUVVI").strip()
    reply_to = str(getattr(settings, "EMAIL_REPLY_TO", "") or invoice.company.email or "").strip()
    payload = EmailMessagePayload(
        to=list(recipients),
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        from_email=from_email,
        from_name=from_name,
        reply_to=reply_to,
        attachments=tuple(attachments),
    )
    try:
        provider = get_email_provider()
        message_id = provider.send(payload)
        return InvoiceEmailDelivery.STATUS_SENT, message_id or provider.name, ""
    except EmailProviderError as exc:
        status = InvoiceEmailDelivery.STATUS_UNCERTAIN if exc.transient else InvoiceEmailDelivery.STATUS_FAILED
        return status, "", str(exc)[:500]


def auto_send_invoice_email(invoice, *, actor=None):
    """Envía automáticamente el correo tras validar cuando PDF y XML/ZIP están listos (una sola vez)."""
    if not getattr(settings, "EMAIL_AUTO_SEND_ON_VALIDATION", False):
        return None
    if invoice.status != SalesInvoice.STATUS_VALIDATED:
        return None
    attempt = _latest_attempt(invoice)
    if attempt and attempt.simulated:
        return None
    if not latest_document(invoice, InvoiceDocument.TYPE_PDF):
        return None
    if not (
        latest_document(invoice, InvoiceDocument.TYPE_ATTACHED_DOCUMENT)
        or latest_document(invoice, InvoiceDocument.TYPE_XML)
    ):
        return None
    if invoice.email_deliveries.filter(
        status__in=[
            InvoiceEmailDelivery.STATUS_PENDING,
            InvoiceEmailDelivery.STATUS_REQUESTED,
            InvoiceEmailDelivery.STATUS_SENT,
            InvoiceEmailDelivery.STATUS_UNCERTAIN,
        ]
    ).exists():
        return None
    snapshot = invoice.customer_snapshot or {}
    if snapshot.get("consumer_final"):
        return None
    raw_email = str(snapshot.get("email") or "").strip().lower()
    if not raw_email or not EMAIL_RE.match(raw_email):
        return None
    delivery, created = create_delivery(invoice, [raw_email], actor=actor)
    if created:
        return send_delivery(delivery.pk)
    return delivery


def send_delivery(delivery_id):
    delivery = InvoiceEmailDelivery.objects.select_related("invoice", "invoice__company").get(pk=delivery_id)
    if delivery.status in (
        InvoiceEmailDelivery.STATUS_SENT,
        InvoiceEmailDelivery.STATUS_UNCERTAIN,
        InvoiceEmailDelivery.STATUS_REQUESTED,
    ):
        return delivery
    claimed = InvoiceEmailDelivery.objects.filter(
        pk=delivery.pk, status=InvoiceEmailDelivery.STATUS_PENDING
    ).update(status=InvoiceEmailDelivery.STATUS_REQUESTED, updated_at=timezone.now())
    if not claimed:
        return InvoiceEmailDelivery.objects.get(pk=delivery.pk)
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
