"""Recuperación, integridad y almacenamiento privado de documentos fiscales MATIAS."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import ssl
import urllib.error
import urllib.request
import zipfile
from urllib.parse import quote, urlencode, urljoin, urlparse

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.utils import timezone

from apps.dian.matias_service import build_matias_url, decrypt_secret

from .document_storage import build_document_key, get_document_storage
from .models import InvoiceDocument, SalesInvoice

SIGNING_SALT = "nuvvi-invoice-document"
MAX_DOCUMENT_BYTES = 25 * 1024 * 1024


class DocumentError(Exception):
    def __init__(self, message, code="document_error", status_code=400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _context(company):
    from .emission import _connection

    connection, link = _connection(company)
    return connection, link, decrypt_secret(connection.encrypted_access_token)


def _api_host(connection) -> str:
    return (urlparse(connection.base_url).hostname or "").lower()


def _allowed_hosts(connection) -> set[str]:
    hosts = set()
    api = _api_host(connection)
    if api:
        hosts.add(api)
    endpoint = urlparse(getattr(settings, "R2_ENDPOINT_URL", "") or "").hostname
    if endpoint:
        hosts.add(endpoint.lower())
    private = urlparse(getattr(settings, "MEDIA_PRIVATE_BASE_URL", "") or "").hostname
    if private:
        hosts.add(private.lower())
    for item in str(getattr(settings, "MATIAS_DOCUMENT_ALLOWED_HOSTS", "") or "").split(","):
        item = item.strip().lower()
        if item:
            hosts.add(item)
    return hosts


def _host_allowed(url: str, connection) -> bool:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in _allowed_hosts(connection):
        return True
    return host == "matias-api.com" or host.endswith(".matias-api.com") or host.endswith(".cloudflarestorage.com")


def _raw_request(connection, endpoint, *, method="GET", token=None, body=None, accept="application/json", timeout=25, content_type=None):
    url = build_matias_url(connection.base_url, endpoint)
    headers = {"Accept": accept}
    if body is not None:
        headers["Content-Type"] = content_type or "application/json"
    if token and (urlparse(url).hostname or "").lower() == _api_host(connection):
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        url, data=body.encode("utf-8") if isinstance(body, str) else body, method=method, headers=headers
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            content_type = response.headers.get("Content-Type", "")
            content = response.read(MAX_DOCUMENT_BYTES + 1)
            return {"ok": 200 <= status < 300, "status_code": status, "content_type": content_type, "content": content, "error": ""}
    except urllib.error.HTTPError as exc:
        content = exc.read(MAX_DOCUMENT_BYTES + 1)
        return {"ok": False, "status_code": exc.code, "content_type": exc.headers.get("Content-Type", "") if exc.headers else "", "content": content, "error": content[:500].decode("utf-8", "ignore")}
    except (urllib.error.URLError, ssl.SSLError, OSError, ValueError) as exc:
        return {"ok": False, "status_code": 0, "content_type": "", "content": b"", "error": str(exc)}


def _download_external(url: str, connection, token: str | None):
    if not _host_allowed(url, connection):
        raise DocumentError("El proveedor devolvió una URL de documento no autorizada.", code="document_host_not_allowed", status_code=502)
    headers = {"Accept": "*/*"}
    if token and (urlparse(url).hostname or "").lower() == _api_host(connection):
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            content = response.read(MAX_DOCUMENT_BYTES + 1)
            if len(content) > MAX_DOCUMENT_BYTES:
                raise DocumentError("El documento excede el tamaño permitido.", code="document_too_large", status_code=413)
            return content, response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        raise DocumentError(f"No se pudo descargar el documento (HTTP {exc.code}).", code="document_download_failed", status_code=502)
    except (urllib.error.URLError, ssl.SSLError, OSError) as exc:
        raise DocumentError(f"No se pudo descargar el documento: {exc}", code="document_download_failed", status_code=502)


def _json_or_none(response):
    if not response.get("ok"):
        return None
    content_type = (response.get("content_type") or "").lower()
    content = response.get("content") or b""
    if "json" not in content_type and not content.lstrip().startswith(b"{"):
        return None
    try:
        return json.loads(content.decode("utf-8", "ignore"))
    except (ValueError, UnicodeDecodeError):
        return None


def _find_string(value, keys, depth=0):
    if depth > 4:
        return ""
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in keys and isinstance(item, str) and item.strip():
                return item.strip()
        for item in value.values():
            found = _find_string(item, keys, depth + 1)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_string(item, keys, depth + 1)
            if found:
                return found
    return ""


def _find_base64(value, depth=0):
    if depth > 4:
        return ""
    if isinstance(value, dict):
        for key, item in value.items():
            if "base64" in str(key).lower() and isinstance(item, str) and len(item) > 40:
                return item
        for item in value.values():
            found = _find_base64(item, depth + 1)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_base64(item, depth + 1)
            if found:
                return found
    return ""


def _track_ids(invoice, attempt):
    candidates = [
        invoice.cufe,
        invoice.fiscal_number,
        attempt.matias_uuid if attempt else "",
        attempt.fiscal_number if attempt else "",
        str(invoice.document_uuid or ""),
    ]
    seen, result = set(), []
    for value in candidates:
        value = str(value or "").strip()
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _latest_attempt(invoice):
    return invoice.emission_attempts.order_by("-attempt_number").first()


def _dian_document_stem(invoice: SalesInvoice) -> str:
    """Construye el identificador estándar DIAN: {NIT10}{PT3}{AA2}{Consecutivo8}."""
    company = getattr(invoice, "company", None)
    nit_digits = "".join(ch for ch in str(getattr(company, "nit", "") or "") if ch.isdigit())
    nit10 = nit_digits.zfill(10)[-10:] if nit_digits else "0000000000"
    pt3 = "000"
    dt = getattr(invoice, "validated_at", None) or getattr(invoice, "issued_at", None) or timezone.now()
    aa2 = dt.strftime("%y")
    raw_number = str(getattr(invoice, "fiscal_number", "") or getattr(invoice, "display_number", "") or "").strip()
    digits = "".join(ch for ch in raw_number if ch.isdigit())
    if digits:
        seq8 = digits.zfill(8)[-8:]
    else:
        alnum = "".join(ch for ch in raw_number if ch.isalnum()) or str(invoice.pk).replace("-", "")[:8]
        seq8 = alnum.zfill(8)[-8:]
    return f"{nit10}{pt3}{aa2}{seq8}"


def dian_document_filename(invoice: SalesInvoice, document_type: str, content: bytes = b"") -> str:
    """Nombre oficial DIAN para almacenamiento, descarga y empaquetado ZIP."""
    stem = _dian_document_stem(invoice)
    if document_type == InvoiceDocument.TYPE_PDF:
        return f"fv{stem}.pdf"
    if document_type == InvoiceDocument.TYPE_XML:
        return f"fv{stem}.xml"
    if document_type == InvoiceDocument.TYPE_ATTACHED_DOCUMENT:
        if content and content.lstrip().startswith(b"<"):
            return f"ad{stem}.xml"
        if content and content.startswith(b"PK"):
            return f"ad{stem}.zip"
        return f"ad{stem}.xml"
    if document_type == InvoiceDocument.TYPE_ZIP:
        return f"z{stem}.zip"
    return f"fv{stem}.bin"


def _guess_mime(document_type, content):
    if document_type == InvoiceDocument.TYPE_PDF or content.startswith(b"%PDF"):
        return "application/pdf"
    if content.lstrip().startswith(b"<"):
        return "application/xml"
    if document_type in (InvoiceDocument.TYPE_ZIP, InvoiceDocument.TYPE_ATTACHED_DOCUMENT) or content.startswith(b"PK"):
        return "application/zip"
    return "application/octet-stream"


def _extension_for(mime):
    return {
        "application/pdf": ".pdf",
        "application/xml": ".xml",
        "text/xml": ".xml",
        "application/zip": ".zip",
    }.get(mime, ".bin")


def _source_for(environment):
    return (
        InvoiceDocument.SOURCE_MATIAS_PRODUCTION
        if environment == "production"
        else InvoiceDocument.SOURCE_MATIAS_SANDBOX
    )


def store_document(invoice, document_type, content, *, name="", mime_type="", provider_identifier="", source="", template_id=""):
    if not content:
        raise DocumentError("El documento está vacío.", code="document_empty")
    if len(content) > MAX_DOCUMENT_BYTES:
        raise DocumentError("El documento excede el tamaño permitido.", code="document_too_large", status_code=413)
    sha256 = hashlib.sha256(content).hexdigest()
    mime_type = mime_type or _guess_mime(document_type, content)
    name = name or dian_document_filename(invoice, document_type, content)
    source = source or _source_for(invoice.environment)
    now = timezone.now()
    with transaction.atomic():
        latest = (
            InvoiceDocument.objects.select_for_update()
            .filter(company=invoice.company, environment=invoice.environment, invoice=invoice, document_type=document_type)
            .order_by("-version")
            .first()
        )
        if latest and latest.sha256 == sha256 and latest.status == InvoiceDocument.STATUS_AVAILABLE and latest.storage_key:
            InvoiceDocument.objects.filter(pk=latest.pk).update(
                verified_at=now, integrity_status=InvoiceDocument.INTEGRITY_OK, updated_at=now
            )
            latest.refresh_from_db()
            return latest, False
        if latest and latest.status != InvoiceDocument.STATUS_AVAILABLE and not latest.sha256:
            version = latest.version
        else:
            version = (latest.version + 1) if latest else 1
        storage = get_document_storage()
        key = build_document_key(
            environment=invoice.environment,
            company_id=invoice.company_id,
            invoice_id=invoice.id,
            document_type=document_type,
            version=version,
            extension=_extension_for(mime_type),
        )
        storage.put(key, content, content_type=mime_type, cache_control="private, no-store")
        document, _ = InvoiceDocument.objects.update_or_create(
            company=invoice.company,
            environment=invoice.environment,
            invoice=invoice,
            document_type=document_type,
            version=version,
            defaults={
                "source": source,
                "provider_identifier": str(provider_identifier or "")[:160],
                "name": name[:255],
                "mime_type": mime_type[:120],
                "size_bytes": len(content),
                "sha256": sha256,
                "storage_key": key,
                "status": InvoiceDocument.STATUS_AVAILABLE,
                "template_id": str(template_id or "")[:80],
                "integrity_status": InvoiceDocument.INTEGRITY_OK,
                "error": "",
                "retrieved_at": now,
                "verified_at": now,
            },
        )
    return document, True


def _record_failure(invoice, document_type, error, *, source=""):
    now = timezone.now()
    with transaction.atomic():
        latest = (
            InvoiceDocument.objects.select_for_update()
            .filter(company=invoice.company, environment=invoice.environment, invoice=invoice, document_type=document_type)
            .order_by("-version")
            .first()
        )
        if latest and latest.status == InvoiceDocument.STATUS_AVAILABLE:
            return latest
        if latest:
            InvoiceDocument.objects.filter(pk=latest.pk).update(
                status=InvoiceDocument.STATUS_MISSING,
                error=str(error)[:1000],
                integrity_status=InvoiceDocument.INTEGRITY_PENDING,
                updated_at=now,
            )
            latest.refresh_from_db()
            return latest
        return InvoiceDocument.objects.create(
            company=invoice.company,
            environment=invoice.environment,
            invoice=invoice,
            document_type=document_type,
            source=source or _source_for(invoice.environment),
            status=InvoiceDocument.STATUS_MISSING,
            error=str(error)[:1000],
            integrity_status=InvoiceDocument.INTEGRITY_PENDING,
        )


def _with_client_uuid(endpoint: str, client_uuid: str = "") -> str:
    if not client_uuid:
        return endpoint
    sep = "&" if "?" in endpoint else "?"
    return f"{endpoint}{sep}{urlencode({'client_uuid': client_uuid})}"


def _fetch_pdf(connection, token, track_ids, *, regenerate, client_uuid: str = ""):
    for track_id in track_ids:
        params = {"regenerate": 1 if regenerate else 0}
        if client_uuid:
            params["client_uuid"] = client_uuid
        response = _raw_request(
            connection,
            f"/documents/pdf/{quote(track_id, safe='')}?{urlencode(params)}",
            method="POST",
            token=token,
        )
        data = _json_or_none(response)
        if data:
            path = _find_string(data, {"path", "url", "file", "pdf_url", "document_url"})
            if path:
                if path.startswith("/"):
                    path = urljoin(connection.base_url + "/", path.lstrip("/"))
                content, _ = _download_external(path, connection, token)
                if content.startswith(b"%PDF"):
                    return content, track_id, "application/pdf"
            encoded = _find_base64(data)
            if encoded:
                content = base64.b64decode(encoded, validate=False)
                if content.startswith(b"%PDF"):
                    return content, track_id, "application/pdf"
        if response.get("ok") and (response.get("content") or b"").startswith(b"%PDF"):
            return response["content"], track_id, "application/pdf"
    raise DocumentError("MATIAS no devolvió un PDF utilizable.", code="pdf_unavailable", status_code=502)


def _fetch_xml(connection, token, track_ids, *, client_uuid: str = ""):
    for track_id in track_ids:
        response = _raw_request(
            connection,
            _with_client_uuid(f"/documents/xml/{quote(track_id, safe='')}", client_uuid),
            method="GET",
            token=token,
            accept="application/xml, text/xml, */*",
        )
        content = response.get("content") or b""
        if response.get("ok") and content.lstrip().startswith(b"<"):
            return content, track_id, "application/xml"
        data = _json_or_none(response)
        if data:
            path = _find_string(data, {"path", "url", "file", "xml_url"})
            if path:
                if path.startswith("/"):
                    path = urljoin(connection.base_url + "/", path.lstrip("/"))
                downloaded, _ = _download_external(path, connection, token)
                if downloaded.lstrip().startswith(b"<"):
                    return downloaded, track_id, "application/xml"
            encoded = _find_base64(data)
            if encoded:
                decoded = base64.b64decode(encoded, validate=False)
                if decoded.lstrip().startswith(b"<"):
                    return decoded, track_id, "application/xml"
        # Respaldo oficial MATIAS: GET /documents/{uuid} (XmlBase64Bytes) o /documents/{uuid}/files
        doc_resp = _raw_request(
            connection,
            _with_client_uuid(f"/documents/{quote(track_id, safe='')}", client_uuid),
            method="GET",
            token=token,
        )
        doc_data = _json_or_none(doc_resp)
        if isinstance(doc_data, dict):
            xml_b64 = doc_data.get("XmlBase64Bytes") or (doc_data.get("data") or {}).get("XmlBase64Bytes") if isinstance(doc_data.get("data"), dict) else doc_data.get("XmlBase64Bytes")
            if isinstance(xml_b64, str) and len(xml_b64) > 20:
                try:
                    decoded = base64.b64decode(xml_b64, validate=False)
                    if decoded.lstrip().startswith(b"<"):
                        return decoded, track_id, "application/xml"
                except Exception:
                    pass
    raise DocumentError("El XML no está disponible (puede requerir un plan pago).", code="xml_unavailable", status_code=502)


def _fetch_attached(connection, token, track_ids, *, client_uuid: str = ""):
    for track_id in track_ids:
        response = _raw_request(
            connection,
            _with_client_uuid(f"/documents/attached/{quote(track_id, safe='')}", client_uuid),
            method="POST",
            token=token,
            accept="application/json, application/zip, application/octet-stream, */*",
        )
        content = response.get("content") or b""
        if response.get("ok") and content and not content.lstrip().startswith(b"{"):
            mime = "application/xml" if content.lstrip().startswith(b"<") else "application/zip"
            return content, track_id, mime
        data = _json_or_none(response)
        if data:
            att_obj = data.get("attachedDocument") or data.get("AttachedDocument")
            encoded = (att_obj.get("data") if isinstance(att_obj, dict) else "") or _find_base64(data)
            if isinstance(encoded, str) and len(encoded) > 40:
                try:
                    decoded = base64.b64decode(encoded, validate=False)
                    if decoded.lstrip().startswith((b"<", b"PK")):
                        mime = "application/xml" if decoded.lstrip().startswith(b"<") else "application/zip"
                        return decoded, track_id, mime
                except Exception:
                    pass
            path = _find_string(data, {"url", "zip_url", "attached_url", "path", "file"})
            if path:
                if path.startswith("/"):
                    path = urljoin(connection.base_url + "/", path.lstrip("/"))
                if path.startswith("https://"):
                    try:
                        downloaded, _ = _download_external(path, connection, token)
                        mime = "application/xml" if downloaded.lstrip().startswith(b"<") else "application/zip"
                        return downloaded, track_id, mime
                    except DocumentError:
                        pass
        # Respaldo oficial MATIAS: GET /documents/{uuid}/files
        files_resp = _raw_request(
            connection,
            _with_client_uuid(f"/documents/{quote(track_id, safe='')}/files", client_uuid),
            method="GET",
            token=token,
        )
        files_data = _json_or_none(files_resp)
        if files_data:
            path = _find_string(files_data, {"zip_url", "attached_url", "url", "path", "file"})
            if path:
                if path.startswith("/"):
                    path = urljoin(connection.base_url + "/", path.lstrip("/"))
                if path.startswith("https://"):
                    try:
                        downloaded, _ = _download_external(path, connection, token)
                        mime = "application/xml" if downloaded.lstrip().startswith(b"<") else "application/zip"
                        return downloaded, track_id, mime
                    except DocumentError:
                        pass
    raise DocumentError("MATIAS no devolvió adjuntos utilizables.", code="attached_unavailable", status_code=502)


def recover_invoice_documents(invoice, *, actor=None, regenerate=False):
    """Recupera y conserva PDF/XML/adjuntos. Nunca modifica el estado fiscal."""
    invoice = SalesInvoice.objects.select_related("company").get(pk=invoice.pk)
    if invoice.status != SalesInvoice.STATUS_VALIDATED:
        raise DocumentError("Solo se recuperan documentos de facturas validadas.", code="invoice_not_validated")
    attempt = _latest_attempt(invoice)
    if attempt and attempt.simulated:
        return {
            "simulated": True,
            "documents": list(invoice.documents.values("id", "document_type", "status", "size_bytes", "sha256")),
            "message": "Documento simulado: no existen archivos fiscales reales para recuperar.",
        }
    connection, link, token = _context(invoice.company)
    client_uuid = str(getattr(link, "matias_client_uuid", "") or "")
    track_ids = _track_ids(invoice, attempt)
    if not track_ids:
        raise DocumentError("La factura no tiene identificador fiscal para recuperar documentos.", code="track_id_missing")
    if not invoice.cufe and attempt and isinstance(attempt.response_summary, dict):
        summary_cufe = str(attempt.response_summary.get("XmlDocumentKey") or "").strip()
        if summary_cufe:
            SalesInvoice.objects.filter(pk=invoice.pk).update(cufe=summary_cufe)
            invoice.cufe = summary_cufe
    source = _source_for(invoice.environment)
    own_pdf = bool(getattr(settings, "NUVVI_PDF_ENGINE_ENABLED", True))
    results = []

    if own_pdf:
        from .pdf_renderer import PdfRenderError, render_invoice_pdf

        try:
            pdf_bytes, template_version = render_invoice_pdf(invoice, attempt=attempt)
            document, _created = store_document(
                invoice,
                InvoiceDocument.TYPE_PDF,
                pdf_bytes,
                mime_type="application/pdf",
                provider_identifier=template_version,
                source=InvoiceDocument.SOURCE_LOCAL,
            )
            results.append({"type": InvoiceDocument.TYPE_PDF, "status": "available", "document_id": str(document.pk)})
        except PdfRenderError as exc:
            _record_failure(invoice, InvoiceDocument.TYPE_PDF, str(exc), source=InvoiceDocument.SOURCE_LOCAL)
            results.append({"type": InvoiceDocument.TYPE_PDF, "status": "failed", "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            _record_failure(invoice, InvoiceDocument.TYPE_PDF, "No se pudo generar el PDF local.", source=InvoiceDocument.SOURCE_LOCAL)
            results.append({"type": InvoiceDocument.TYPE_PDF, "status": "failed", "error": str(exc)[:200]})

    fetchers = [
        (InvoiceDocument.TYPE_XML, lambda: _fetch_xml(connection, token, track_ids, client_uuid=client_uuid)),
        (InvoiceDocument.TYPE_ATTACHED_DOCUMENT, lambda: _fetch_attached(connection, token, track_ids, client_uuid=client_uuid)),
    ]
    if not own_pdf:
        fetchers.insert(0, (InvoiceDocument.TYPE_PDF, lambda: _fetch_pdf(connection, token, track_ids, regenerate=regenerate, client_uuid=client_uuid)))

    for document_type, fetcher in fetchers:
        try:
            content, provider_id, mime = fetcher()
            document, _created = store_document(
                invoice,
                document_type,
                content,
                mime_type=mime,
                provider_identifier=provider_id,
                source=source,
            )
            results.append({"type": document_type, "status": "available", "document_id": str(document.pk)})
        except DocumentError as exc:
            _record_failure(invoice, document_type, str(exc), source=source)
            results.append({"type": document_type, "status": "missing", "error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - no debe romper el flujo fiscal
            _record_failure(invoice, document_type, "No se pudo recuperar el documento.", source=source)
            results.append({"type": document_type, "status": "failed", "error": str(exc)[:200]})

    zip_doc = build_invoice_dian_zip(invoice)
    if zip_doc:
        results.append({"type": InvoiceDocument.TYPE_ZIP, "status": "available", "document_id": str(zip_doc.pk)})
    return {"simulated": False, "documents": results}


def build_invoice_dian_zip(invoice: SalesInvoice) -> InvoiceDocument | None:
    """Empaqueta el PDF personalizado de NUVVI y el AttachedDocument/XML en un único ZIP DIAN."""
    pdf_doc = latest_document(invoice, InvoiceDocument.TYPE_PDF)
    attached_doc = latest_document(invoice, InvoiceDocument.TYPE_ATTACHED_DOCUMENT)
    xml_doc = latest_document(invoice, InvoiceDocument.TYPE_XML)
    if not pdf_doc or (not attached_doc and not xml_doc):
        return None

    storage = get_document_storage()
    try:
        pdf_bytes = storage.get(pdf_doc.storage_key)
    except Exception:  # noqa: BLE001
        return None
    if not pdf_bytes:
        return None

    pdf_name = dian_document_filename(invoice, InvoiceDocument.TYPE_PDF)
    ad_name = dian_document_filename(invoice, InvoiceDocument.TYPE_ATTACHED_DOCUMENT, b"<")
    xml_name = dian_document_filename(invoice, InvoiceDocument.TYPE_XML)
    zip_name = dian_document_filename(invoice, InvoiceDocument.TYPE_ZIP)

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
                                    entry_name = entry.split("/")[-1] or ad_name
                                    zf.writestr(entry_name, src_zip.read(entry))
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

    document, _created = store_document(
        invoice,
        InvoiceDocument.TYPE_ZIP,
        buf.getvalue(),
        name=zip_name,
        mime_type="application/zip",
        provider_identifier=zip_name,
        source=InvoiceDocument.SOURCE_LOCAL,
    )
    return document


def schedule_document_recovery(invoice, *, attempt=None, regenerate=False):
    if not getattr(settings, "INVOICE_DOCUMENT_AUTO_RECOVERY", False):
        return False
    if attempt is not None and attempt.simulated:
        return False
    if invoice.status != SalesInvoice.STATUS_VALIDATED:
        return False
    from .tasks import recover_invoice_documents_task

    transaction.on_commit(lambda: recover_invoice_documents_task.delay(str(invoice.pk), regenerate))
    return True


def latest_document(invoice, document_type):
    return (
        invoice.documents.filter(document_type=document_type, status=InvoiceDocument.STATUS_AVAILABLE)
        .order_by("-version", "-created_at")
        .first()
    )


def document_availability(invoice):
    result = {}
    for document_type in (
        InvoiceDocument.TYPE_PDF,
        InvoiceDocument.TYPE_XML,
        InvoiceDocument.TYPE_ATTACHED_DOCUMENT,
        InvoiceDocument.TYPE_ZIP,
    ):
        document = latest_document(invoice, document_type)
        failed = (
            invoice.documents.filter(document_type=document_type).order_by("-version", "-created_at").first()
            if not document
            else None
        )
        result[document_type] = {
            "available": bool(document),
            "document_id": str(document.pk) if document else "",
            "size_bytes": document.size_bytes if document else 0,
            "status": "available" if document else (failed.status if failed else "pending"),
            "error": (failed.error if failed else ""),
        }
    return result


def sign_document_token(document: InvoiceDocument, ttl: int | None = None) -> str:
    ttl = ttl or int(getattr(settings, "INVOICE_DOCUMENT_URL_TTL", 300))
    return signing.dumps({"d": str(document.pk)}, salt=SIGNING_SALT, compress=True)


def read_document_token(token: str, ttl: int | None = None) -> str:
    ttl = ttl or int(getattr(settings, "INVOICE_DOCUMENT_URL_TTL", 300))
    try:
        data = signing.loads(token, salt=SIGNING_SALT, max_age=ttl)
    except signing.BadSignature as exc:
        raise DocumentError("El enlace del documento expiró o no es válido.", code="document_token_invalid", status_code=403) from exc
    document_id = data.get("d") if isinstance(data, dict) else None
    if not document_id:
        raise DocumentError("El enlace del documento no es válido.", code="document_token_invalid", status_code=403)
    return document_id
