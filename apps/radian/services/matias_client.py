from __future__ import annotations

import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from apps.companies.models import Company, CompanyProviderLink
from apps.dian.matias_service import build_matias_url, decrypt_secret, get_connection, matias_request


class RadianIntegrationError(Exception):
    """Error controlado al comunicarse con MATIAS RADIAN."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        error_code: str = "",
        payload: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code
        self.payload = payload or {}


def resolve_matias_context(company: Company) -> dict[str, Any]:
    """Resuelve conexión MATIAS, token y client_uuid para la empresa y su ambiente."""
    env = "production" if company.environment == "production" else "sandbox"
    connection = get_connection(env)
    link = CompanyProviderLink.objects.filter(
        company=company,
        provider=CompanyProviderLink.PROVIDER_MATIAS,
        environment=env,
    ).first()
    client_uuid = (link.matias_client_uuid if link else "") or ""
    token = decrypt_secret(connection.encrypted_access_token) if connection.encrypted_access_token else ""
    return {
        "environment": env,
        "connection": connection,
        "token": token,
        "client_uuid": client_uuid,
        "link": link,
    }


def _append_client_uuid(endpoint: str, client_uuid: str) -> str:
    if not client_uuid:
        return endpoint
    parsed = urllib.parse.urlsplit(endpoint)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    if "client_uuid" not in query:
        query["client_uuid"] = [client_uuid]
    encoded = urllib.parse.urlencode(query, doseq=True)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, encoded, parsed.fragment))


def call_matias_radian(
    company: Company,
    endpoint: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: int | None = None,
) -> dict[str, Any]:
    """Ejecuta una petición JSON autenticada contra /events/* o catálogos MATIAS."""
    ctx = resolve_matias_context(company)
    connection = ctx["connection"]
    token = ctx["token"]
    if not token:
        raise RadianIntegrationError(
            "La conexión con MATIAS no tiene un token PAT configurado para este ambiente.",
            status_code=503,
            error_code="MATIAS_TOKEN_MISSING",
        )
    final_endpoint = _append_client_uuid(endpoint, ctx["client_uuid"])
    result = matias_request(
        connection,
        final_endpoint,
        method=method,
        token=token,
        payload=payload,
        timeout=timeout,
    )
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    if result.get("status_code") == 403 and data.get("error_code") == "RECEPTION_NOT_IN_PLAN":
        from apps.radian.models import RadianCompanyConfig

        RadianCompanyConfig.objects.update_or_create(
            company=company,
            environment=ctx["environment"],
            defaults={
                "last_plan_status": "reception_not_in_plan",
                "last_plan_message": data.get("message")
                or "El plan actual no incluye recepción de facturas ni eventos RADIAN.",
            },
        )
        raise RadianIntegrationError(
            data.get("message") or "El plan actual no incluye recepción ni eventos RADIAN.",
            status_code=403,
            error_code="RECEPTION_NOT_IN_PLAN",
            payload=data,
        )
    if not result.get("ok"):
        status_code = int(result.get("status_code") or 503)
        error_code = str(data.get("error_code") or result.get("error_type") or "")
        message = str(data.get("message") or result.get("error") or "Error de comunicación con MATIAS.")
        raise RadianIntegrationError(
            message,
            status_code=status_code,
            error_code=error_code,
            payload=data,
        )
    return result


def download_matias_binary(company: Company, endpoint: str, *, timeout: int = 30) -> dict[str, Any]:
    """Descarga un binario (XML/ZIP/EML) desde MATIAS manejando errores JSON 403/404."""
    ctx = resolve_matias_context(company)
    connection = ctx["connection"]
    token = ctx["token"]
    if not token or not connection.base_url:
        raise RadianIntegrationError(
            "La conexión con MATIAS no está configurada para descargar archivos.",
            status_code=503,
            error_code="MATIAS_NOT_CONFIGURED",
        )
    url = build_matias_url(connection.base_url, _append_client_uuid(endpoint, ctx["client_uuid"]))
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "*/*",
        },
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content = resp.read()
            headers = dict(resp.headers.items())
            content_type = resp.headers.get("Content-Type", "application/octet-stream")
            return {
                "ok": True,
                "status_code": resp.status,
                "headers": headers,
                "content_type": content_type,
                "bytes": content,
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            }
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        content_type = exc.headers.get("Content-Type", "") if exc.headers else ""
        data: dict[str, Any] = {}
        if raw and "json" in content_type.lower():
            try:
                data = json.loads(raw.decode("utf-8", errors="ignore"))
            except json.JSONDecodeError:
                data = {}
        raise RadianIntegrationError(
            str(data.get("message") or f"Error HTTP {exc.code} descargando archivo."),
            status_code=exc.code,
            error_code=str(data.get("error_code") or ""),
            payload=data,
        ) from exc
    except (ssl.SSLError, TimeoutError, Exception) as exc:
        raise RadianIntegrationError(
            f"No fue posible descargar el archivo desde MATIAS: {exc}",
            status_code=503,
            error_code="DOWNLOAD_UNAVAILABLE",
        ) from exc
