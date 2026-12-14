"""Marca blanca de correos, plantillas de representación gráfica y membresías MATIAS."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import uuid
from urllib.parse import quote, urlencode

from django.utils import timezone
from PIL import Image

from apps.dian.matias_service import decrypt_secret, get_connection
from apps.media.models import MediaAsset
from apps.media.services import open_variant

from .documents import DocumentError, _json_or_none, _raw_request
from .models import EmailBrandingConfig, InvoiceVisualConfig

ALLOWED_BRANDING_FIELDS = {
    "properties",
    "greeting_text",
    "body_text",
    "footer_text",
    "subject_template",
    "is_active",
}
COLOR_KEYS = {"primary_color", "secondary_color", "border_color"}
MAX_TEXT = 4000


def _connection(environment: str):
    connection = get_connection(environment)
    if not connection.enabled or not connection.base_url or not connection.encrypted_access_token:
        raise DocumentError(
            "La conexión MATIAS del ambiente no está activa o no tiene token.",
            code="matias_not_configured",
            status_code=503,
        )
    return connection, decrypt_secret(connection.encrypted_access_token)


def _validate_branding(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise DocumentError("Configuración de marca inválida.", code="branding_invalid")
    clean = {}
    for key, value in payload.items():
        if key not in ALLOWED_BRANDING_FIELDS:
            continue
        if key == "properties":
            if not isinstance(value, dict):
                raise DocumentError("Las propiedades de color deben ser un objeto.", code="branding_invalid")
            props = {}
            for color_key in COLOR_KEYS:
                color = value.get(color_key)
                if color is None:
                    continue
                color = str(color).strip()
                if color and not (color.startswith("#") and len(color) in (4, 7)):
                    raise DocumentError(f"Color inválido: {color_key}.", code="branding_invalid")
                props[color_key] = color
            if value.get("hide_pdf_signature") is not None:
                props["hide_pdf_signature"] = bool(value.get("hide_pdf_signature"))
            if value.get("pdf_signature_text") is not None:
                props["pdf_signature_text"] = str(value.get("pdf_signature_text"))[:MAX_TEXT]
            clean[key] = props
        elif key == "is_active":
            clean[key] = bool(value)
        else:
            text = str(value or "")
            if len(text) > MAX_TEXT:
                raise DocumentError(f"El campo {key} excede el tamaño permitido.", code="branding_invalid")
            clean[key] = text
    return clean


def _record(environment, email_type):
    record, _ = EmailBrandingConfig.objects.get_or_create(
        environment=environment, email_type=email_type
    )
    return record


def serialize_branding(record: EmailBrandingConfig):
    return {
        "environment": record.environment,
        "email_type": record.email_type,
        "configuration": record.configuration,
        "logo_url": record.logo_url,
        "logo_asset_id": record.logo_asset_id,
        "is_active": record.is_active,
        "last_synced_at": record.last_synced_at,
        "last_error": record.last_error,
        "updated_at": record.updated_at,
    }


def get_branding(environment: str, email_type: str = "INVOICE"):
    record = _record(environment, email_type)
    connection, token = _connection(environment)
    response = _raw_request(connection, "/settings/email-branding", token=token)
    data = _json_or_none(response)
    if not response.get("ok") or not isinstance(data, dict):
        record.last_error = "No se pudo consultar la marca en MATIAS; se muestra la última copia local."
        record.save(update_fields=["last_error", "updated_at"])
        return record, False
    records = data.get("dataRecords", {}).get("data") if isinstance(data.get("dataRecords"), dict) else None
    items = records if isinstance(records, list) else []
    match = next((item for item in items if str(item.get("email_type")) == email_type), None)
    if match:
        record.configuration = {
            "properties": match.get("properties") or {},
            "greeting_text": match.get("greeting_text") or "",
            "body_text": match.get("body_text") or "",
            "footer_text": match.get("footer_text") or "",
            "subject_template": match.get("subject_template") or "",
        }
        record.logo_url = match.get("logo_url") or ""
        record.logo_asset_id = str(match.get("logo_asset_id") or "")
        record.is_active = bool(match.get("is_active"))
        record.last_synced_at = timezone.now()
        record.last_error = ""
        record.save()
    return record, True


def save_branding(environment: str, email_type: str, payload: dict, *, actor=None):
    clean = _validate_branding(payload)
    connection, token = _connection(environment)
    response = _raw_request(
        connection,
        f"/settings/email-branding/{email_type}",
        method="PUT",
        token=token,
        body=json.dumps(clean),
    )
    data = _json_or_none(response) or {}
    if not response.get("ok") or (isinstance(data, dict) and data.get("success") is False):
        message = str(data.get("message") or response.get("error") or "MATIAS rechazó la configuración de marca.")[:500]
        raise DocumentError(message, code="branding_update_failed", status_code=502)
    record = _record(environment, email_type)
    record.configuration = clean
    record.is_active = bool(clean.get("is_active", record.is_active))
    record.last_synced_at = timezone.now()
    record.last_error = ""
    record.updated_by = actor
    record.save()
    return record


def preview_branding(environment: str, email_type: str, payload: dict):
    connection, token = _connection(environment)
    body = {
        key: str(payload.get(key) or "")
        for key in ("greeting_text", "body_text", "footer_text", "subject_template")
        if key in payload
    }
    response = _raw_request(
        connection,
        f"/settings/email-branding/{email_type}/preview",
        method="POST",
        token=token,
        body=json.dumps(body),
    )
    data = _json_or_none(response) or {}
    if not response.get("ok"):
        raise DocumentError("No se pudo generar la previsualización.", code="branding_preview_failed", status_code=502)
    return data.get("dataRecord") or data


def upload_branding_logo(environment: str, email_type: str, *, filename: str, content: bytes, content_type: str, actor=None):
    if len(content) > 512 * 1024:
        raise DocumentError("El logo de correo excede 512 KB.", code="logo_too_large", status_code=413)
    if content_type not in ("image/png", "image/jpeg", "image/gif"):
        raise DocumentError("El logo debe ser PNG, JPEG o GIF.", code="logo_invalid_type")
    connection, token = _connection(environment)
    boundary = f"----NuvviBoundary{uuid.uuid4().hex}"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="logo"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")
    response = _raw_request(
        connection,
        f"/settings/email-branding/{email_type}/logo",
        method="POST",
        token=token,
        body=body,
        content_type=f"multipart/form-data; boundary={boundary}",
    )
    data = _json_or_none(response) or {}
    if not response.get("ok"):
        raise DocumentError("MATIAS rechazó el logo.", code="logo_upload_failed", status_code=502)
    record = _record(environment, email_type)
    record_data = data.get("dataRecord") if isinstance(data.get("dataRecord"), dict) else {}
    record.logo_url = record_data.get("logo_url") or record.logo_url
    record.logo_asset_id = str(record_data.get("logo_asset_id") or record.logo_asset_id or "")
    record.last_synced_at = timezone.now()
    record.updated_by = actor
    record.save()
    return record


def available_templates(environment: str, client_uuid: str = ""):
    connection, token = _connection(environment)
    params = {"client_uuid": client_uuid} if client_uuid else {}
    query = urlencode(params)
    endpoint = "/company/templates/available" + (f"?{query}" if query else "")
    response = _raw_request(connection, endpoint, token=token)
    data = _json_or_none(response) or {}
    if not response.get("ok"):
        raise DocumentError("No se pudieron consultar las plantillas de MATIAS.", code="templates_unavailable", status_code=502)
    return data.get("dataRecords") if isinstance(data, dict) else data


def assign_template(company, *, template_uuid: str, is_default: bool = True, custom_config=None, actor=None):
    connection, token = _connection(company.environment)
    from apps.companies.models import CompanyProviderLink

    link = CompanyProviderLink.objects.filter(
        company=company,
        provider=CompanyProviderLink.PROVIDER_MATIAS,
        environment=company.environment,
    ).exclude(matias_client_uuid="").first()
    if not link:
        raise DocumentError("La empresa no tiene vínculo MATIAS configurado.", code="matias_link_missing")
    payload = {"template_uuid": template_uuid, "is_default": bool(is_default)}
    if custom_config is not None:
        payload["custom_config"] = custom_config
    query = urlencode({"client_uuid": link.matias_client_uuid})
    response = _raw_request(
        connection,
        f"/company/templates/assign?{query}",
        method="POST",
        token=token,
        body=json.dumps(payload),
    )
    data = _json_or_none(response) or {}
    if not response.get("ok") or (isinstance(data, dict) and data.get("success") is False):
        raise DocumentError("MATIAS rechazó la asignación de plantilla.", code="template_assign_failed", status_code=502)
    config, _ = InvoiceVisualConfig.objects.get_or_create(company=company, environment=company.environment)
    config.template_id = str(template_uuid)[:80]
    config.template_config = custom_config or {}
    config.synced_at = timezone.now()
    config.last_error = ""
    config.updated_by = actor
    config.save()
    return config


def customize_template(company, *, template_id: str, blade_content: str, css_content: str = "", actor=None):
    connection, token = _connection(company.environment)
    from apps.companies.models import CompanyProviderLink

    link = CompanyProviderLink.objects.filter(
        company=company,
        provider=CompanyProviderLink.PROVIDER_MATIAS,
        environment=company.environment,
    ).exclude(matias_client_uuid="").first()
    if not link:
        raise DocumentError("La empresa no tiene vínculo MATIAS configurado.", code="matias_link_missing")
    query = urlencode({"client_uuid": link.matias_client_uuid})
    response = _raw_request(
        connection,
        f"/company/templates/{template_id}/customize?{query}",
        method="POST",
        token=token,
        body=json.dumps({"blade_content": blade_content, "css_content": css_content}),
    )
    if not response.get("ok"):
        raise DocumentError("MATIAS rechazó la personalización de plantilla.", code="template_customize_failed", status_code=502)
    config, _ = InvoiceVisualConfig.objects.get_or_create(company=company, environment=company.environment)
    config.synced_at = timezone.now()
    config.updated_by = actor
    config.save(update_fields=["synced_at", "updated_by", "updated_at"])
    return config


def membership_summary(environment: str, client_uuid: str = ""):
    connection, token = _connection(environment)
    params = {"client_uuid": client_uuid} if client_uuid else {}
    query = urlencode(params)
    endpoint = "/memberships/summary" + (f"?{query}" if query else "")
    response = _raw_request(connection, endpoint, token=token)
    data = _json_or_none(response) or {}
    if response.get("status_code") == 404:
        return {"available": False, "summary": {}, "error": "Sin membresía activa."}
    if not response.get("ok"):
        raise DocumentError("No se pudo consultar el consumo de MATIAS.", code="membership_unavailable", status_code=502)
    source = data.get("data") if isinstance(data.get("data"), dict) else {}
    return {
        "available": True,
        "summary": {
            key: source.get(key)
            for key in ("type", "plan_name", "is_unlimited", "valid_until", "limit", "consumed")
            if key in source
        },
        "daily_limit": source.get("daily_limit") if isinstance(source.get("daily_limit"), dict) else {},
        "error": "",
    }


MAX_LOGO_BYTES = 2 * 1024 * 1024
MAX_LOGO_DIMENSION = 1600


def _company_link(company):
    from apps.companies.models import CompanyProviderLink

    return (
        CompanyProviderLink.objects.filter(
            company=company,
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            environment=company.environment,
        )
        .exclude(matias_client_uuid="")
        .first()
    )


def _select_logo_asset(company, asset_id=None):
    query = MediaAsset.objects.filter(
        company=company,
        module=MediaAsset.Module.LOGOS,
        status=MediaAsset.Status.READY,
    )
    if asset_id:
        query = query.filter(pk=asset_id)
    return query.order_by("-created_at").first()


def _png_logo(asset):
    try:
        data, _content_type = open_variant(asset, "full")
    except Exception as exc:  # noqa: BLE001
        raise DocumentError(
            "El logo no está disponible en almacenamiento; vuelve a subirlo.",
            code="logo_unavailable",
            status_code=409,
        ) from exc
    if not data:
        raise DocumentError("El logo no tiene contenido almacenado.", code="logo_empty")
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception as exc:  # noqa: BLE001
        raise DocumentError("El logo no es una imagen válida.", code="logo_invalid") from exc
    if image.mode not in ("RGBA", "RGB"):
        image = image.convert("RGBA")
    if max(image.size) > MAX_LOGO_DIMENSION:
        image.thumbnail((MAX_LOGO_DIMENSION, MAX_LOGO_DIMENSION), Image.Resampling.LANCZOS)
    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    png = output.getvalue()
    if len(png) > MAX_LOGO_BYTES:
        raise DocumentError("El logo excede 2 MB tras convertirlo a PNG.", code="logo_too_large", status_code=413)
    return png


def _first_image_ref(value, depth=0):
    if depth > 4:
        return ""
    if isinstance(value, dict):
        for key in ("full_path_image", "image", "logo_url", "url"):
            item = value.get(key)
            if isinstance(item, str) and item.strip():
                return item.strip()
        for item in value.values():
            found = _first_image_ref(item, depth + 1)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _first_image_ref(item, depth + 1)
            if found:
                return found
    return ""


def sync_company_logo(company, *, asset_id=None, actor=None, force=False):
    """Sincroniza el logo de la empresa con MATIAS (contrato oficial de company image)."""
    config, _ = InvoiceVisualConfig.objects.get_or_create(company=company, environment=company.environment)
    asset = _select_logo_asset(company, asset_id)
    if not asset:
        config.logo_sync_status = "failed"
        config.logo_sync_error = "Sube un logo empresarial antes de sincronizar."
        config.save(update_fields=["logo_sync_status", "logo_sync_error", "updated_at"])
        raise DocumentError("Sube un logo empresarial antes de sincronizar.", code="logo_missing")
    png = _png_logo(asset)
    sha256 = hashlib.sha256(png).hexdigest()
    config.logo_asset = asset
    config.logo_storage_key = asset.object_key or ""
    config.logo_sha256 = sha256
    if not force and config.logo_sync_status == "synced" and config.logo_synced_sha256 == sha256:
        config.save()
        return config, {"status": "already_synced", "sha256": sha256, "remote": config.logo_remote_ref}
    connection, token = _connection(company.environment)
    link = _company_link(company)
    if link and link.matias_client_uuid:
        target = link.matias_client_uuid
        endpoint = f"/company/customers/{quote(target, safe='')}/image"
    else:
        target = str(connection.parent_company_uuid or "").strip()
        if not target:
            raise DocumentError(
                "Falta el UUID de empresa o subcuenta para sincronizar el logo.",
                code="company_uuid_missing",
            )
        endpoint = f"/company/{quote(target, safe='')}/image"
    records = json.dumps(
        {
            "imgdata": f"data:image/png;base64,{base64.b64encode(png).decode('ascii')}",
            "imgname": "logo.png",
        }
    )
    response = _raw_request(
        connection,
        endpoint,
        method="PUT",
        token=token,
        body=json.dumps({"records": records}),
    )
    data = _json_or_none(response) or {}
    if not response.get("ok") or (isinstance(data, dict) and data.get("success") is False):
        status_code = response.get("status_code")
        if status_code in (401, 403):
            message = "MATIAS rechazó las credenciales o permisos del ambiente."
        else:
            message = str(data.get("message") or response.get("error") or "MATIAS rechazó el logo.")[:500]
        config.logo_sync_status = "failed"
        config.logo_sync_error = message
        config.save()
        raise DocumentError(message, code="logo_sync_failed", status_code=502)
    remote = _first_image_ref(data)
    config.logo_sync_status = "synced"
    config.logo_synced_sha256 = sha256
    config.logo_remote_ref = remote[:500]
    config.logo_synced_at = timezone.now()
    config.logo_sync_error = ""
    if remote:
        config.logo_url = remote[:500]
    config.updated_by = actor
    config.save()
    return config, {"status": "synced", "sha256": sha256, "remote": remote, "target": target}


def template_preview(company, template_id):
    connection, token = _connection(company.environment)
    link = _company_link(company)
    query = urlencode({"client_uuid": link.matias_client_uuid}) if link and link.matias_client_uuid else ""
    endpoint = f"/company/templates/{quote(str(template_id), safe='')}/preview" + (f"?{query}" if query else "")
    response = _raw_request(connection, endpoint, token=token)
    data = _json_or_none(response) or {}
    if not response.get("ok"):
        raise DocumentError("No se pudo obtener la vista previa de la plantilla.", code="template_preview_failed", status_code=502)
    return data


def serialize_visual_config(company):
    config = InvoiceVisualConfig.objects.filter(company=company, environment=company.environment).first()
    if not config:
        return {
            "template_id": "",
            "template_name": "",
            "logo_url": "",
            "logo_asset_id": "",
            "logo_sha256": "",
            "logo_sync": {"status": "pending", "synced": False, "synced_at": None, "remote_ref": "", "error": ""},
            "colors": {},
            "template_config": {},
            "synced_at": None,
            "last_error": "",
        }
    return {
        "template_id": config.template_id,
        "template_name": config.template_name,
        "logo_url": config.logo_url,
        "logo_asset_id": str(config.logo_asset_id) if config.logo_asset_id else "",
        "logo_sha256": config.logo_sha256,
        "logo_sync": {
            "status": config.logo_sync_status or "pending",
            "synced": config.logo_sync_status == "synced" and bool(config.logo_synced_sha256) and config.logo_synced_sha256 == config.logo_sha256,
            "synced_at": config.logo_synced_at,
            "remote_ref": config.logo_remote_ref,
            "error": config.logo_sync_error,
        },
        "colors": config.colors,
        "template_config": config.template_config,
        "synced_at": config.synced_at,
        "last_error": config.last_error,
    }
