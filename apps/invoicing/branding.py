"""Marca blanca de correos, plantillas de representación gráfica y membresías MATIAS."""
from __future__ import annotations

import json
import uuid
from urllib.parse import urlencode

from django.utils import timezone

from apps.dian.matias_service import decrypt_secret, get_connection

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
    if len(content) > 2 * 1024 * 1024:
        raise DocumentError("El logo excede 2 MB.", code="logo_too_large", status_code=413)
    if not content_type.startswith("image/"):
        raise DocumentError("El logo debe ser una imagen PNG, JPEG o GIF.", code="logo_invalid_type")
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


def serialize_visual_config(company):
    config = InvoiceVisualConfig.objects.filter(company=company, environment=company.environment).first()
    if not config:
        return {
            "template_id": "",
            "template_name": "",
            "logo_url": "",
            "colors": {},
            "template_config": {},
            "synced_at": None,
            "last_error": "",
        }
    return {
        "template_id": config.template_id,
        "template_name": config.template_name,
        "logo_url": config.logo_url,
        "colors": config.colors,
        "template_config": config.template_config,
        "synced_at": config.synced_at,
        "last_error": config.last_error,
    }
