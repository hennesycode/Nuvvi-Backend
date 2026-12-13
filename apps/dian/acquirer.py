"""Consulta de adquirientes en MATIAS/DIAN con normalización y manejo seguro de errores."""
from __future__ import annotations

import hashlib
import re
from urllib.parse import urlencode

from django.conf import settings
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.audit.services import write_audit_log
from apps.companies.models import CompanyProviderLink

from .matias_service import decrypt_secret, get_connection, get_records, is_token_expired, matias_request

NUMERIC_IDENTIFICATION_CODES = {"11", "12", "13", "21", "22", "31"}


def _result(status, message, *, data=None, warnings=None, provider_code="", http_status=None, response_time_ms=None):
    return {
        "status": status,
        "message": message,
        "data": data or {},
        "warnings": warnings or [],
        "provider_code": provider_code or "",
        "http_status": http_status,
        "response_time_ms": response_time_ms,
    }


def normalize_identification(number):
    value = re.sub(r"\s+", "", str(number or "").strip())
    if not value:
        raise ValueError("El número de identificación es obligatorio.")
    if "-" in value:
        raise ValueError("Envia el número sin guiones ni dígito de verificación.")
    if not re.fullmatch(r"[A-Za-z0-9]+", value):
        raise ValueError("El número de identificación solo admite letras y números.")
    if len(value) > 30:
        raise ValueError("El número de identificación es demasiado largo.")
    return value.upper()


def validate_identification_for_code(number, dian_code):
    if dian_code in NUMERIC_IDENTIFICATION_CODES and not number.isdigit():
        raise ValueError("Este tipo de documento solo admite dígitos.")
    return number


def _identity_catalog(connection):
    sync = connection.catalog_syncs.filter(endpoint="/identity-documents").first()
    if sync and sync.catalog_data:
        return sync.catalog_data, ""
    response = matias_request(connection, "/identity-documents", timeout=5)
    if not response["ok"]:
        return [], "No se pudo consultar el catálogo de tipos de identificación."
    return get_records(response["data"]), ""


def resolve_identity_document(connection, identity_document_id):
    records, error = _identity_catalog(connection)
    if error:
        return None, error
    for item in records or []:
        if str(item.get("id") or "") == str(identity_document_id):
            code = str(item.get("code") or "").strip()
            if not code:
                return None, "El tipo de identificación no tiene código DIAN en el catálogo."
            return {
                "id": str(item.get("id")),
                "code": code,
                "name": str(item.get("document_name") or item.get("name") or item.get("description") or code),
                "abbreviation": str(item.get("abbreviation") or ""),
            }, ""
    return None, "El tipo de identificación no existe en el catálogo sincronizado."


def _success_payload(response_data, number, identity):
    content = response_data.get("content") if isinstance(response_data.get("content"), dict) else {}
    customer = response_data.get("customer") if isinstance(response_data.get("customer"), dict) else {}
    returned_dni = str(customer.get("dni") or "").strip()
    if returned_dni:
        try:
            normalized_returned = normalize_identification(returned_dni)
        except ValueError:
            normalized_returned = ""
        if normalized_returned and normalized_returned != number:
            return _result(
                "mismatch",
                "La identidad devuelta no coincide con el número consultado. No se autocompletó.",
                warnings=["Verifica el tipo y número de identificación antes de continuar."],
                http_status=200,
            )

    name = str(customer.get("company_name") or content.get("ReceiverName") or "").strip()
    email = str(customer.get("email") or content.get("ReceiverEmail") or "").strip()
    if not name and not email:
        return _result(
            "not_found",
            "La DIAN no devolvió nombre ni correo para esta identificación. Puedes registrar el cliente manualmente.",
            http_status=200,
        )

    data = {
        "company_name": name,
        "email": email,
        "dni": number,
        "identity_document_id": str(customer.get("identity_document_id") or identity["id"]),
        "identity_document_code": identity["code"],
        "country_id": str(customer.get("country_id") or ""),
        "city_id": str(customer.get("city_id") or ""),
        "address": str(customer.get("address") or ""),
        "mobile": str(customer.get("mobile") or ""),
    }
    sources = {
        "company_name": "DIAN" if content.get("ReceiverName") else "MATIAS",
        "email": "DIAN" if content.get("ReceiverEmail") else "MATIAS",
        "country_id": "MATIAS" if customer.get("country_id") else "",
        "city_id": "MATIAS" if customer.get("city_id") else "",
        "identity_document_id": "CATALOGO",
    }
    complete = bool(name and email)
    return _result(
        "found" if complete else "partial",
        "Información encontrada." if complete else "Información parcial encontrada; completa los datos faltantes.",
        data={key: value for key, value in data.items() if value},
        warnings=[] if complete else ["La DIAN no devolvió todos los datos."],
        http_status=200,
    )


def _provider_error(response):
    status_code = response.get("status_code") or 0
    data = response.get("data") if isinstance(response.get("data"), dict) else {}
    code = str(data.get("error_code") or data.get("code") or "").strip()
    provider_message = str(data.get("message") or "").strip()
    elapsed = response.get("response_time_ms")
    if response.get("error_type") == "TIMEOUT" or status_code == 504:
        return _result(
            "timeout",
            "La consulta a la DIAN no respondió a tiempo. Puedes continuar manualmente.",
            provider_code=code or "DIAN_TIMEOUT",
            http_status=status_code or None,
            response_time_ms=elapsed,
        )
    if status_code == 403 and code == "NOT_AVAILABLE_IN_SANDBOX":
        return _result(
            "sandbox_unavailable",
            "La consulta automática no está disponible en Sandbox. Registra el cliente manualmente.",
            provider_code=code,
            http_status=status_code,
            response_time_ms=elapsed,
        )
    if status_code == 404:
        return _result(
            "not_found",
            "No se encontró el adquiriente o el certificado de la empresa no está disponible en la DIAN. Puedes continuar manualmente.",
            provider_code=code or "ACQUIRER_NOT_FOUND",
            http_status=status_code,
            response_time_ms=elapsed,
        )
    if status_code == 422:
        return _result(
            "invalid",
            provider_message or "El tipo o número de identificación no es válido para la DIAN.",
            provider_code=code,
            http_status=status_code,
            response_time_ms=elapsed,
        )
    if status_code == 429:
        return _result(
            "rate_limited",
            "Se realizaron demasiadas consultas. Espera unos minutos o registra el cliente manualmente.",
            provider_code=code,
            http_status=status_code,
            response_time_ms=elapsed,
        )
    if status_code == 502:
        return _result(
            "upstream_error",
            "El servicio de la DIAN falló. Puedes continuar manualmente.",
            provider_code=code or "DIAN_UPSTREAM_ERROR",
            http_status=status_code,
            response_time_ms=elapsed,
        )
    if status_code == 503:
        return _result(
            "unavailable",
            "El servicio de consulta no está disponible en este momento. Puedes continuar manualmente.",
            provider_code=code or "DIAN_UNAVAILABLE",
            http_status=status_code,
            response_time_ms=elapsed,
        )
    if status_code in (401, 403):
        return _result(
            "not_configured",
            "La conexión MATIAS no está autorizada para consultar adquirientes.",
            provider_code=code,
            http_status=status_code,
            response_time_ms=elapsed,
        )
    return _result(
        "upstream_error",
        "No fue posible consultar la DIAN. Puedes continuar manualmente.",
        provider_code=code,
        http_status=status_code or None,
        response_time_ms=elapsed,
    )


def lookup_acquirer(*, company, identity_document_id, identification_number, request=None):
    """Consulta /acquirer respetando empresa, ambiente, token y client_uuid del vínculo."""
    if company.environment == "sandbox":
        result = _result(
            "sandbox_unavailable",
            "La consulta automática de adquirientes no está disponible en Sandbox. Registra el cliente manualmente.",
            provider_code="NOT_AVAILABLE_IN_SANDBOX",
            http_status=403,
        )
        _audit(company, result, identity_document_id, identification_number, request)
        return result

    connection = get_connection(company.environment)
    if not connection.enabled or not connection.base_url or not connection.encrypted_access_token or is_token_expired(connection):
        result = _result(
            "not_configured",
            "La empresa no tiene una conexión MATIAS activa con token vigente. Registra el cliente manualmente.",
        )
        _audit(company, result, identity_document_id, identification_number, request)
        return result
    link = CompanyProviderLink.objects.filter(
        company=company,
        provider=CompanyProviderLink.PROVIDER_MATIAS,
        environment=company.environment,
    ).first()
    if not link or not link.matias_client_uuid:
        result = _result(
            "not_configured",
            "La empresa no tiene un vínculo MATIAS con client_uuid para consultar adquirientes.",
        )
        _audit(company, result, identity_document_id, identification_number, request)
        return result

    identity, identity_error = resolve_identity_document(connection, identity_document_id)
    if not identity:
        result = _result("invalid", identity_error or "Tipo de identificación no válido.")
        _audit(company, result, identity_document_id, identification_number, request)
        return result
    try:
        number = validate_identification_for_code(normalize_identification(identification_number), identity["code"])
    except ValueError as exc:
        result = _result("invalid", str(exc), provider_code="INVALID_IDENTIFICATION")
        _audit(company, result, identity_document_id, identification_number, request)
        return result

    query = urlencode(
        {
            "identificationType": identity["code"],
            "identificationNumber": number,
            "client_uuid": link.matias_client_uuid,
        }
    )
    timeout = max(1, int(getattr(settings, "MATIAS_ACQUIRER_TIMEOUT_SECONDS", 8)))
    response = matias_request(
        connection,
        f"/acquirer?{query}",
        token=decrypt_secret(connection.encrypted_access_token),
        timeout=min(timeout, connection.timeout_seconds or timeout),
    )
    if response["ok"] and isinstance(response.get("data"), dict):
        result = _success_payload(response["data"], number, identity)
        result["http_status"] = response.get("status_code")
        result["response_time_ms"] = response.get("response_time_ms")
    else:
        result = _provider_error(response)
    _audit(company, result, identity_document_id, identification_number, request, identity=identity, number=number)
    return result


def _audit(company, result, identity_document_id, identification_number, request, *, identity=None, number=None):
    digest = hashlib.sha256(str(identification_number or "").encode("utf-8")).hexdigest()[:16]
    success = result["status"] in ("found", "partial")
    warning = result["status"] in ("not_found", "sandbox_unavailable", "mismatch", "invalid")
    write_audit_log(
        request=request,
        tenant=company.tenant,
        action="consulta_adquiriente_dian",
        entity="Company",
        entity_id=company.pk,
        status=AuditLog.STATUS_SUCCESS if success else AuditLog.STATUS_WARNING if warning else AuditLog.STATUS_ERROR,
        message=f"Consulta de adquiriente finalizada: {result['status']}.",
        error_message="" if success else result.get("message", ""),
        metadata={
            "environment": company.environment,
            "identity_document_id": str(identity_document_id),
            "identity_document_code": (identity or {}).get("code", ""),
            "identification_hash": digest,
            "result": result["status"],
            "provider_code": result.get("provider_code", ""),
            "http_status": result.get("http_status"),
            "response_time_ms": result.get("response_time_ms"),
            "checked_at": timezone.now().isoformat(),
        },
    )
