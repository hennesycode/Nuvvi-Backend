from __future__ import annotations

import base64
import hashlib
import html
import uuid
from typing import Any

from django.utils import timezone

from apps.invoicing.document_storage import get_document_storage
from apps.support_documents.models import SupportAdjustmentNote, SupportDocument, SupportDocumentFile


def build_ds_storage_key(
    *,
    environment: str,
    company_id,
    document_id,
    file_type: str,
    extension: str,
) -> str:
    now = timezone.now()
    env = "production" if environment == "production" else "sandbox"
    ext = extension if extension.startswith(".") else f".{extension}"
    return (
        f"fiscal/{env}/private/companies/{company_id}/support-documents/"
        f"{now.year}/{now.month:02d}/{document_id}/{file_type.lower()}-{uuid.uuid4().hex[:8]}{ext}"
    )


def store_support_file(
    *,
    company_id,
    environment: str,
    file_type: str,
    file_name: str,
    mime_type: str,
    data: bytes,
    support_document: SupportDocument | None = None,
    adjustment_note: SupportAdjustmentNote | None = None,
) -> SupportDocumentFile:
    sha = hashlib.sha256(data).hexdigest()
    ext = file_name.rsplit(".", 1)[-1] if "." in file_name else "bin"
    doc_id = support_document.id if support_document else adjustment_note.id
    key = build_ds_storage_key(
        environment=environment,
        company_id=company_id,
        document_id=doc_id,
        file_type=file_type,
        extension=ext,
    )
    storage = get_document_storage()
    storage.put(key, data, content_type=mime_type)
    return SupportDocumentFile.objects.create(
        support_document=support_document,
        adjustment_note=adjustment_note,
        file_type=file_type,
        file_name=file_name,
        mime_type=mime_type,
        size_bytes=len(data),
        sha256_hash=sha,
        storage_key=key,
    )


def render_support_document_html(doc: SupportDocument) -> str:
    """Plantilla HTML/PDF propia de NUVVI para Documento Soporte (nunca dice Factura de Venta)."""
    snap = doc.supplier_snapshot or {}
    supplier_name = html.escape(str(snap.get("company_name") or doc.supplier.contact.company_name))
    supplier_dni = html.escape(str(snap.get("dni") or doc.supplier.contact.dni))
    lines_rows = "".join(
        f"<tr><td>{html.escape(l.description)}</td><td>{l.quantity:.2f}</td>"
        f"<td>$ {l.unit_price:,.2f}</td><td>$ {l.line_extension_amount:,.2f}</td></tr>"
        for l in doc.lines.all()
    )
    return (
        "<!DOCTYPE html><html lang='es'><head><meta charset='utf-8'>"
        "<style>body{font-family:Arial,sans-serif;color:#102F4B;padding:24px;}"
        "h1{font-size:16px;margin:0;}table{width:100%;border-collapse:collapse;margin-top:16px;font-size:12px;}"
        "th,td{border:1px solid #D9ECFA;padding:6px;text-align:left;}</style></head><body>"
        "<h1>DOCUMENTO SOPORTE EN ADQUISICIONES EFECTUADAS A SUJETOS NO OBLIGADOS A EXPEDIR FACTURA</h1>"
        f"<p><strong>Adquiriente:</strong> {html.escape(doc.company.legal_name)} (NIT {html.escape(doc.company.nit)})</p>"
        f"<p><strong>Proveedor:</strong> {supplier_name} (ID {supplier_dni})</p>"
        f"<p><strong>Número fiscal:</strong> {html.escape(doc.fiscal_number or 'Pendiente de conciliación')}"
        + (f" · <strong>Ref. interna:</strong> {html.escape(doc.internal_reference)}" if doc.internal_reference else "")
        + f" · <strong>Fecha operación:</strong> {doc.operation_date.isoformat()}</p>"
        f"<p><strong>CUDS:</strong> <span style='font-family:monospace'>{html.escape(doc.cuds)}</span></p>"
        f"<table><thead><tr><th>Concepto</th><th>Cantidad</th><th>Vr. Unitario</th><th>Total</th></tr></thead>"
        f"<tbody>{lines_rows}</tbody></table>"
        f"<p><strong>Total fiscal:</strong> $ {doc.total_fiscal:,.2f} · "
        f"<strong>Retenciones informativas:</strong> $ {doc.retention_total:,.2f}</p>"
        "<p style='font-size:10px;color:#526E85'>Representación gráfica generada por NUVVI.</p></body></html>"
    )


def render_adjustment_note_html(note: SupportAdjustmentNote) -> str:
    """Plantilla HTML/PDF propia de NUVVI para Nota de Ajuste al Documento Soporte."""
    src = note.source_document
    snap = src.supplier_snapshot or {}
    supplier_name = html.escape(str(snap.get("company_name") or src.supplier.contact.company_name))
    supplier_dni = html.escape(str(snap.get("dni") or src.supplier.contact.dni))
    lines_rows = "".join(
        f"<tr><td>{html.escape(l.description)}</td><td>{l.quantity:.2f}</td>"
        f"<td>$ {l.unit_price:,.2f}</td><td>$ {l.line_extension_amount:,.2f}</td></tr>"
        for l in note.lines.all()
    )
    return (
        "<!DOCTYPE html><html lang='es'><head><meta charset='utf-8'>"
        "<style>body{font-family:Arial,sans-serif;color:#102F4B;padding:24px;}"
        "h1{font-size:16px;margin:0;}table{width:100%;border-collapse:collapse;margin-top:16px;font-size:12px;}"
        "th,td{border:1px solid #D9ECFA;padding:6px;text-align:left;}</style></head><body>"
        "<h1>NOTA DE AJUSTE AL DOCUMENTO SOPORTE ELECTRÓNICO</h1>"
        f"<p><strong>Adquiriente:</strong> {html.escape(note.company.legal_name)} (NIT {html.escape(note.company.nit)})</p>"
        f"<p><strong>Proveedor:</strong> {supplier_name} (ID {supplier_dni})</p>"
        f"<p><strong>Número fiscal:</strong> {html.escape(note.fiscal_number or 'Pendiente de conciliación')} · "
        f"<strong>Documento origen:</strong> {html.escape(src.fiscal_number or 'Pendiente de conciliación')}</p>"
        f"<p><strong>CUDS documento origen:</strong> <span style='font-family:monospace'>{html.escape(src.cuds)}</span></p>"
        f"<p><strong>CUDS:</strong> <span style='font-family:monospace'>{html.escape(note.cuds)}</span></p>"
        f"<table><thead><tr><th>Concepto</th><th>Cantidad</th><th>Vr. Unitario</th><th>Total</th></tr></thead>"
        f"<tbody>{lines_rows}</tbody></table>"
        f"<p><strong>Total fiscal:</strong> $ {note.total_fiscal:,.2f}</p>"
        "<p style='font-size:10px;color:#526E85'>Representación gráfica generada por NUVVI.</p></body></html>"
    )


def _try_render_pdf(html_text: str) -> bytes | None:
    """Genera PDF binario real mediante Playwright+Chromium cuando está disponible."""
    try:
        from apps.invoicing.pdf_renderer import render_html_to_pdf

        pdf_bytes = render_html_to_pdf(html_text)
        if pdf_bytes and pdf_bytes.startswith(b"%PDF"):
            return pdf_bytes
    except Exception:
        return None
    return None


def persist_support_response_files(doc_or_note: SupportDocument | SupportAdjustmentNote, response_data: dict[str, Any]) -> None:
    """Guarda XML, AttachedDocument, PDF binario (cuando aplica) y representación HTML propia NUVVI en R2 privado."""
    is_note = isinstance(doc_or_note, SupportAdjustmentNote)
    file_prefix = "NA" if is_note else "DS"
    doc_kw = {"adjustment_note": doc_or_note} if is_note else {"support_document": doc_or_note}
    num = doc_or_note.fiscal_number or doc_or_note.internal_reference or str(doc_or_note.id)[:8]

    xml_b64 = response_data.get("XmlBase64Bytes")
    if xml_b64:
        try:
            xml_bytes = base64.b64decode(xml_b64)
            store_support_file(
                company_id=doc_or_note.company_id,
                environment=doc_or_note.environment,
                file_type="XML",
                file_name=f"{file_prefix}_{num}.xml",
                mime_type="application/xml",
                data=xml_bytes,
                **doc_kw,
            )
        except Exception:
            pass

    attached = response_data.get("AttachedDocument")
    if isinstance(attached, dict) and attached.get("data"):
        try:
            ad_bytes = base64.b64decode(attached["data"])
            store_support_file(
                company_id=doc_or_note.company_id,
                environment=doc_or_note.environment,
                file_type="ATTACHED_DOC",
                file_name=f"ad_{num}.xml",
                mime_type="application/xml",
                data=ad_bytes,
                **doc_kw,
            )
        except Exception:
            pass

    html_text = render_adjustment_note_html(doc_or_note) if is_note else render_support_document_html(doc_or_note)
    pdf_bytes = _try_render_pdf(html_text)
    if pdf_bytes:
        store_support_file(
            company_id=doc_or_note.company_id,
            environment=doc_or_note.environment,
            file_type="PDF",
            file_name=f"{file_prefix}_{num}.pdf",
            mime_type="application/pdf",
            data=pdf_bytes,
            **doc_kw,
        )

    store_support_file(
        company_id=doc_or_note.company_id,
        environment=doc_or_note.environment,
        file_type="HTML_REPRESENTATION",
        file_name=f"{file_prefix}_{num}.html",
        mime_type="text/html",
        data=html_text.encode("utf-8"),
        **doc_kw,
    )


def read_support_file_bytes(doc_file: SupportDocumentFile) -> bytes:
    return get_document_storage().get(doc_file.storage_key)


def build_support_zip_bytes(doc_or_note: SupportDocument | SupportAdjustmentNote) -> bytes:
    """Empaqueta en ZIP los archivos fiscales disponibles del Documento Soporte o Nota de Ajuste."""
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in doc_or_note.files.all():
            try:
                zf.writestr(f.file_name, read_support_file_bytes(f))
            except Exception:
                continue
    return buf.getvalue()


def send_support_document_email(doc_or_note: SupportDocument | SupportAdjustmentNote, *, recipient_email: str) -> dict[str, Any]:
    """Envía representación y contenedor ZIP del Documento Soporte o Nota de Ajuste mediante Brevo/SMTP."""
    from django.conf import settings

    from apps.invoicing.email_providers import EmailAttachment, EmailMessagePayload, get_email_provider

    clean_to = str(recipient_email or "").strip()
    if not clean_to:
        raise ValueError("Indica un correo de destino válido.")

    is_note = isinstance(doc_or_note, SupportAdjustmentNote)
    label = "Nota de Ajuste Documento Soporte" if is_note else "Documento Soporte Electrónico"
    prefix_name = "NA" if is_note else "DS"
    zip_bytes = build_support_zip_bytes(doc_or_note)
    num = doc_or_note.fiscal_number or doc_or_note.internal_reference or str(doc_or_note.id)[:8]
    subject = f"{label} {num} · {doc_or_note.company.legal_name}"
    html_body = render_adjustment_note_html(doc_or_note) if is_note else render_support_document_html(doc_or_note)
    text_body = (
        f"{label} {num}\n"
        f"Emisor: {doc_or_note.company.legal_name}\n"
        f"CUDS: {doc_or_note.cuds or 'Pendiente'}\n"
        f"Total: {doc_or_note.total_fiscal}"
    )
    payload = EmailMessagePayload(
        to=[clean_to],
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        from_email=str(getattr(settings, "EMAIL_FROM_ADDRESS", "") or "").strip(),
        from_name=str(getattr(settings, "EMAIL_FROM_NAME", "") or doc_or_note.company.legal_name or "NUVVI").strip(),
        reply_to=str(getattr(settings, "EMAIL_REPLY_TO", "") or doc_or_note.company.email or "").strip(),
        attachments=(
            EmailAttachment(
                filename=f"{prefix_name}_{num}.zip",
                content=zip_bytes,
                mime_type="application/zip",
            ),
        ),
    )
    provider = get_email_provider()
    result = provider.send(payload)
    return {"sent": True, "to": clean_to, "provider_result": result}
