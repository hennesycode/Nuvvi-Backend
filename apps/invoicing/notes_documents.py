"""Recuperación documental, PDF propio, ZIP DIAN y entrega por correo para Notas Crédito/Débito."""
from __future__ import annotations

import hashlib
import io
import zipfile

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.utils import timezone

from apps.dian.matias_service import decrypt_secret

from .document_storage import build_document_key, get_document_storage
from .documents import (
    MAX_DOCUMENT_BYTES,
    DocumentError,
    _extension_for,
    _fetch_attached,
    _fetch_xml,
    _guess_mime,
    _source_for,
)
from .emission import _connection
from .email_providers import EmailAttachment, EmailMessagePayload, EmailProviderError, get_email_provider
from .email_templates import build_note_email_content, build_note_email_subject
from .models import ElectronicNote, ElectronicNoteDocument, ElectronicNoteEmailDelivery, InvoiceDocument
from .notifications import normalize_recipients
from .pdf_renderer import PdfRenderError, render_note_pdf

NOTE_SIGNING_SALT = "nuvvi-note-document"


def dian_note_filename(note: ElectronicNote, document_type: str, content: bytes = b"") -> str:
    """Nombre estándar DIAN para Notas Crédito (nc) y Débito (nd): {nc|nd|ad|z}{NIT10}{PT3}{AA2}{Seq8}."""
    company = getattr(note, "company", None)
    nit_digits = "".join(ch for ch in str(getattr(company, "nit", "") or "") if ch.isdigit())
    nit10 = nit_digits.zfill(10)[-10:] if nit_digits else "0000000000"
    dt = getattr(note, "validated_at", None) or getattr(note, "issued_at", None) or timezone.now()
    aa2 = dt.strftime("%y")
    raw_number = str(getattr(note, "fiscal_number", "") or getattr(note, "display_number", "") or "").strip()
    digits = "".join(ch for ch in raw_number if ch.isdigit())
    seq8 = digits.zfill(8)[-8:] if digits else ("".join(ch for ch in raw_number if ch.isalnum()) or str(note.pk).replace("-", "")[:8]).zfill(8)[-8:]
    stem = f"{nit10}000{aa2}{seq8}"
    prefix = "nc" if note.note_type == ElectronicNote.TYPE_CREDIT else "nd"

    if document_type == InvoiceDocument.TYPE_PDF:
        return f"{prefix}{stem}.pdf"
    if document_type == InvoiceDocument.TYPE_XML:
        return f"{prefix}{stem}.xml"
    if document_type == InvoiceDocument.TYPE_ATTACHED_DOCUMENT:
        return f"ad{stem}.zip" if content and content.startswith(b"PK") else f"ad{stem}.xml"
    if document_type == InvoiceDocument.TYPE_ZIP:
        return f"z{stem}.zip"
    return f"{prefix}{stem}.bin"


def store_note_document(
    note: ElectronicNote,
    document_type: str,
    content: bytes,
    *,
    name: str = "",
    mime_type: str = "",
    provider_identifier: str = "",
    source: str = "",
):
    if not content:
        raise DocumentError("El documento está vacío.", code="document_empty")
    if len(content) > MAX_DOCUMENT_BYTES:
        raise DocumentError("El documento excede el tamaño permitido.", code="document_too_large", status_code=413)
    sha256 = hashlib.sha256(content).hexdigest()
    mime_type = mime_type or _guess_mime(document_type, content)
    name = name or dian_note_filename(note, document_type, content)
    source = source or _source_for(note.environment)
    now = timezone.now()
    with transaction.atomic():
        latest = (
            ElectronicNoteDocument.objects.select_for_update()
            .filter(company=note.company, environment=note.environment, note=note, document_type=document_type)
            .order_by("-version")
            .first()
        )
        if latest and latest.sha256 == sha256 and latest.status == InvoiceDocument.STATUS_AVAILABLE and latest.storage_key:
            ElectronicNoteDocument.objects.filter(pk=latest.pk).update(
                verified_at=now, integrity_status=InvoiceDocument.INTEGRITY_OK, updated_at=now
            )
            latest.refresh_from_db()
            return latest, False
        version = latest.version if (latest and latest.status != InvoiceDocument.STATUS_AVAILABLE and not latest.sha256) else ((latest.version + 1) if latest else 1)
        storage = get_document_storage()
        key = build_document_key(
            environment=note.environment,
            company_id=note.company_id,
            invoice_id=f"notes/{note.id}",
            document_type=document_type,
            version=version,
            extension=_extension_for(mime_type),
        )
        storage.put(key, content, content_type=mime_type, cache_control="private, no-store")
        document, _ = ElectronicNoteDocument.objects.update_or_create(
            company=note.company,
            environment=note.environment,
            note=note,
            document_type=document_type,
            version=version,
            defaults={
                "status": InvoiceDocument.STATUS_AVAILABLE,
                "source": source,
                "storage_key": key,
                "name": name,
                "mime_type": mime_type,
                "size_bytes": len(content),
                "sha256": sha256,
                "provider_identifier": provider_identifier[:160],
                "integrity_status": InvoiceDocument.INTEGRITY_OK,
                "verified_at": now,
                "error": "",
            },
        )
    return document, True


def latest_note_document(note: ElectronicNote, document_type: str) -> ElectronicNoteDocument | None:
    return (
        note.documents.filter(document_type=document_type, status=InvoiceDocument.STATUS_AVAILABLE)
        .order_by("-version", "-created_at")
        .first()
    )


def note_document_availability(note: ElectronicNote) -> dict:
    result = {}
    for document_type in (
        InvoiceDocument.TYPE_PDF,
        InvoiceDocument.TYPE_XML,
        InvoiceDocument.TYPE_ATTACHED_DOCUMENT,
        InvoiceDocument.TYPE_ZIP,
    ):
        document = latest_note_document(note, document_type)
        failed = note.documents.filter(document_type=document_type).order_by("-version", "-created_at").first() if not document else None
        result[document_type] = {
            "available": bool(document),
            "document_id": str(document.pk) if document else "",
            "size_bytes": document.size_bytes if document else 0,
            "status": "available" if document else (failed.status if failed else "pending"),
            "error": (failed.error if failed else ""),
        }
    return result


def build_note_dian_zip(note: ElectronicNote) -> ElectronicNoteDocument | None:
    pdf_doc = latest_note_document(note, InvoiceDocument.TYPE_PDF)
    attached_doc = latest_note_document(note, InvoiceDocument.TYPE_ATTACHED_DOCUMENT)
    xml_doc = latest_note_document(note, InvoiceDocument.TYPE_XML)
    if not pdf_doc or (not attached_doc and not xml_doc):
        return None
    storage = get_document_storage()
    try:
        pdf_bytes = storage.get(pdf_doc.storage_key)
    except Exception:  # noqa: BLE001
        return None
    if not pdf_bytes:
        return None

    pdf_name = dian_note_filename(note, InvoiceDocument.TYPE_PDF)
    ad_name = dian_note_filename(note, InvoiceDocument.TYPE_ATTACHED_DOCUMENT, b"<")
    xml_name = dian_note_filename(note, InvoiceDocument.TYPE_XML)
    zip_name = dian_note_filename(note, InvoiceDocument.TYPE_ZIP)

    buf = io.BytesIO()
    has_xml_entry = False
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(pdf_name, pdf_bytes)
        if attached_doc and attached_doc.storage_key:
            try:
                att_bytes = storage.get(attached_doc.storage_key)
            except Exception:  # noqa: BLE001
                att_bytes = b""
            if att_bytes:
                if att_bytes.startswith(b"PK"):
                    try:
                        with zipfile.ZipFile(io.BytesIO(att_bytes), "r") as src_zip:
                            for entry in src_zip.namelist():
                                if entry.lower().endswith(".xml"):
                                    zf.writestr(entry.split("/")[-1] or ad_name, src_zip.read(entry))
                                    has_xml_entry = True
                    except zipfile.BadZipFile:
                        pass
                elif att_bytes.lstrip().startswith(b"<"):
                    zf.writestr(ad_name, att_bytes)
                    has_xml_entry = True
        if not has_xml_entry and xml_doc and xml_doc.storage_key:
            try:
                xml_bytes = storage.get(xml_doc.storage_key)
            except Exception:  # noqa: BLE001
                xml_bytes = b""
            if xml_bytes:
                zf.writestr(xml_name, xml_bytes)
                has_xml_entry = True
    if not has_xml_entry:
        return None

    document, _ = store_note_document(
        note,
        InvoiceDocument.TYPE_ZIP,
        buf.getvalue(),
        name=zip_name,
        mime_type="application/zip",
        provider_identifier=zip_name,
        source=InvoiceDocument.SOURCE_LOCAL,
    )
    return document


def _record_note_doc_failure(note, document_type, message, *, source):
    ElectronicNoteDocument.objects.create(
        company=note.company,
        environment=note.environment,
        note=note,
        document_type=document_type,
        status=InvoiceDocument.STATUS_MISSING,
        source=source,
        error=str(message)[:400],
    )


def recover_note_documents(note: ElectronicNote) -> dict:
    if note.status != ElectronicNote.STATUS_VALIDATED:
        raise DocumentError("La nota aún no está validada por la DIAN.", code="note_not_validated", status_code=409)
    attempt = note.emission_attempts.order_by("-attempt_number").first()
    if attempt and attempt.simulated:
        return {"simulated": True, "documents": []}

    connection, link = _connection(note.company)
    if not connection or not connection.enabled:
        raise DocumentError("La empresa no tiene una conexión MATIAS activa.", code="connection_missing", status_code=409)
    token = decrypt_secret(connection.encrypted_access_token)
    client_uuid = (link.matias_client_uuid if link else "") or ""

    track_ids = []
    for cand in (note.cude, note.matias_uuid, getattr(attempt, "cude", ""), getattr(attempt, "matias_uuid", "")):
        cand = str(cand or "").strip()
        if cand and cand not in track_ids:
            track_ids.append(cand)
    if not track_ids:
        raise DocumentError("La nota validada no tiene CUDE o UUID de proveedor.", code="track_id_missing", status_code=409)

    source = _source_for(note.environment)
    results = []
    if getattr(settings, "NUVVI_PDF_ENGINE_ENABLED", True):
        try:
            pdf_bytes, tpl_ver = render_note_pdf(note, attempt=attempt)
            doc, _ = store_note_document(
                note,
                InvoiceDocument.TYPE_PDF,
                pdf_bytes,
                mime_type="application/pdf",
                provider_identifier=tpl_ver,
                source=InvoiceDocument.SOURCE_LOCAL,
            )
            results.append({"type": InvoiceDocument.TYPE_PDF, "status": "available", "document_id": str(doc.pk)})
        except PdfRenderError as exc:
            _record_note_doc_failure(note, InvoiceDocument.TYPE_PDF, str(exc), source=InvoiceDocument.SOURCE_LOCAL)
            results.append({"type": InvoiceDocument.TYPE_PDF, "status": "failed", "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            _record_note_doc_failure(note, InvoiceDocument.TYPE_PDF, "No se pudo generar el PDF local.", source=InvoiceDocument.SOURCE_LOCAL)
            results.append({"type": InvoiceDocument.TYPE_PDF, "status": "failed", "error": str(exc)[:200]})

    for document_type, fetcher in (
        (InvoiceDocument.TYPE_XML, lambda: _fetch_xml(connection, token, track_ids, client_uuid=client_uuid)),
        (InvoiceDocument.TYPE_ATTACHED_DOCUMENT, lambda: _fetch_attached(connection, token, track_ids, client_uuid=client_uuid)),
    ):
        try:
            content, provider_id, mime = fetcher()
            doc, _ = store_note_document(
                note,
                document_type,
                content,
                mime_type=mime,
                provider_identifier=provider_id,
                source=source,
            )
            results.append({"type": document_type, "status": "available", "document_id": str(doc.pk)})
        except DocumentError as exc:
            _record_note_doc_failure(note, document_type, str(exc), source=source)
            results.append({"type": document_type, "status": "missing", "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            _record_note_doc_failure(note, document_type, "No se pudo recuperar el documento.", source=source)
            results.append({"type": document_type, "status": "failed", "error": str(exc)[:200]})

    zip_doc = build_note_dian_zip(note)
    if zip_doc:
        results.append({"type": InvoiceDocument.TYPE_ZIP, "status": "available", "document_id": str(zip_doc.pk)})
    return {"simulated": False, "documents": results}


def sign_note_document_token(document: ElectronicNoteDocument, ttl: int | None = None) -> str:
    return signing.dumps({"nd": str(document.pk)}, salt=NOTE_SIGNING_SALT, compress=True)


def read_note_document_token(token: str, ttl: int | None = None) -> str:
    ttl = ttl or int(getattr(settings, "INVOICE_DOCUMENT_URL_TTL", 300))
    try:
        data = signing.loads(token, salt=NOTE_SIGNING_SALT, max_age=ttl)
    except signing.BadSignature as exc:
        raise DocumentError("El enlace del documento expiró o no es válido.", code="document_token_invalid", status_code=403) from exc
    doc_id = data.get("nd") if isinstance(data, dict) else None
    if not doc_id:
        raise DocumentError("El enlace del documento no es válido.", code="document_token_invalid", status_code=403)
    return str(doc_id)


def _collect_note_attachments(note: ElectronicNote) -> list[EmailAttachment]:
    attempt = note.emission_attempts.order_by("-attempt_number").first()
    if attempt and attempt.simulated:
        return []
    pdf_doc = latest_note_document(note, InvoiceDocument.TYPE_PDF)
    attached_doc = latest_note_document(note, InvoiceDocument.TYPE_ATTACHED_DOCUMENT)
    xml_doc = latest_note_document(note, InvoiceDocument.TYPE_XML)
    if not pdf_doc or (not attached_doc and not xml_doc):
        try:
            recover_note_documents(note)
        except Exception:  # noqa: BLE001
            pass
        pdf_doc = pdf_doc or latest_note_document(note, InvoiceDocument.TYPE_PDF)
        attached_doc = attached_doc or latest_note_document(note, InvoiceDocument.TYPE_ATTACHED_DOCUMENT)
        xml_doc = xml_doc or latest_note_document(note, InvoiceDocument.TYPE_XML)

    storage = get_document_storage()
    zip_doc = latest_note_document(note, InvoiceDocument.TYPE_ZIP) or build_note_dian_zip(note)
    if zip_doc and zip_doc.storage_key:
        try:
            zip_bytes = storage.get(zip_doc.storage_key)
        except Exception:  # noqa: BLE001
            zip_bytes = b""
        if zip_bytes:
            return [
                EmailAttachment(
                    filename=zip_doc.name or dian_note_filename(note, InvoiceDocument.TYPE_ZIP),
                    content=zip_bytes,
                    mime_type="application/zip",
                )
            ]

    attachments: list[EmailAttachment] = []
    for doc in (pdf_doc, attached_doc, xml_doc):
        if not doc or not doc.storage_key:
            continue
        try:
            content = storage.get(doc.storage_key)
        except Exception:  # noqa: BLE001
            continue
        if content:
            attachments.append(
                EmailAttachment(
                    filename=doc.name or dian_note_filename(note, doc.document_type, content),
                    content=content,
                    mime_type=doc.mime_type or "application/octet-stream",
                )
            )
    return attachments


def send_note_email(note: ElectronicNote, *, recipients, actor=None, force=False):
    if note.status != ElectronicNote.STATUS_VALIDATED:
        raise DocumentError("La nota aún no está validada por la DIAN.", code="note_not_validated", status_code=409)
    clean_recipients = normalize_recipients(recipients)
    with transaction.atomic():
        locked = ElectronicNote.objects.select_for_update().get(pk=note.pk)
        recent = (
            locked.email_deliveries.filter(
                status__in=[
                    ElectronicNoteEmailDelivery._meta.get_field("status").choices[0][0],  # pending
                    "requested",
                    "sent",
                ]
            )
            .order_by("-created_at")
            .first()
        )
        if recent and not force and set(recent.recipients or []) == set(clean_recipients) and (timezone.now() - recent.created_at).total_seconds() < 120:
            return recent, False
        attempt_num = (locked.email_deliveries.order_by("-attempt").values_list("attempt", flat=True).first() or 0) + 1
        delivery = ElectronicNoteEmailDelivery.objects.create(
            company=locked.company,
            environment=locked.environment,
            note=locked,
            recipients=clean_recipients,
            attempt=attempt_num,
            status="pending",
            created_by=actor,
        )

    attachments = _collect_note_attachments(note)
    subject = build_note_email_subject(note)
    html_body, text_body = build_note_email_content(
        note,
        attachment_names=tuple(a.filename for a in attachments),
    )
    payload = EmailMessagePayload(
        to=clean_recipients,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        from_email=str(getattr(settings, "EMAIL_FROM_ADDRESS", "") or "").strip(),
        from_name=str(getattr(settings, "EMAIL_FROM_NAME", "") or note.company.legal_name or "NUVVI").strip(),
        reply_to=str(getattr(settings, "EMAIL_REPLY_TO", "") or note.company.email or "").strip(),
        attachments=tuple(attachments),
    )
    try:
        provider = get_email_provider()
        msg_id = provider.send(payload)
        status, error = "sent", ""
    except EmailProviderError as exc:
        status, msg_id, error = ("uncertain" if exc.transient else "failed"), "", str(exc)[:500]

    delivery.status = status
    delivery.provider_message_id = str(msg_id or "")[:200]
    delivery.error = error
    if status == "sent":
        delivery.sent_at = timezone.now()
    delivery.save(update_fields=["status", "provider_message_id", "error", "sent_at"])
    return delivery, True


def auto_send_note_email(note: ElectronicNote, *, actor=None):
    if not getattr(settings, "EMAIL_AUTO_SEND_ON_VALIDATION", False):
        return None
    if note.status != ElectronicNote.STATUS_VALIDATED:
        return None
    attempt = note.emission_attempts.order_by("-attempt_number").first()
    if attempt and attempt.simulated:
        return None
    if not latest_note_document(note, InvoiceDocument.TYPE_PDF):
        return None
    if not (latest_note_document(note, InvoiceDocument.TYPE_ATTACHED_DOCUMENT) or latest_note_document(note, InvoiceDocument.TYPE_XML)):
        return None
    if note.email_deliveries.filter(status__in=["pending", "requested", "sent", "uncertain"]).exists():
        return None
    email = str((note.customer_snapshot or {}).get("email") or "").strip()
    if not email:
        return None
    try:
        delivery, _ = send_note_email(note, recipients=[email], actor=actor)
        return delivery
    except DocumentError:
        return None
