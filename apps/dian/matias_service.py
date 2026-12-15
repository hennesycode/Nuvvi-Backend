import base64
import hashlib
import json
import socket
import ssl
import time
import urllib.error
import urllib.request
from datetime import datetime
from urllib.parse import urlencode, urlparse

from cryptography.fernet import Fernet
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.audit.services import write_audit_log

from .models import MatiasCatalogSync, MatiasConnection, MatiasDocumentOperation


SANDBOX_URL = "https://sandbox-api.matias-api.com/api/ubl2.1"
CATALOG_ENDPOINTS = [
    ("destination-environment", "Ambientes destino"),
    ("document-type", "Tipos de documento"),
    ("payment-methods", "Métodos de pago"),
    ("payment-means", "Medios de pago"),
    ("identity-documents", "Tipos de identificación"),
    ("organization-type", "Tipos de organización"),
    ("fiscal-regime", "Régimen fiscal"),
    ("accounting-regime", "Régimen contable"),
    ("delivery-conditions", "Condiciones de entrega"),
    ("correction-notes", "Notas de corrección"),
    ("discount-codes", "Códigos de descuento"),
    ("operation-type", "Tipos de operación"),
    ("taxes", "Impuestos"),
    ("quantity-units", "Unidades de medida"),
    ("type-item-identifications", "Identificación de ítems"),
    ("reference-price", "Precios de referencia"),
    ("cities", "Ciudades"),
    ("departments", "Departamentos"),
    ("countries", "Países"),
    ("currencies", "Monedas"),
]


def get_default_url(environment):
    if environment == MatiasConnection.ENVIRONMENT_PRODUCTION:
        # MATIAS assigns the production root per contract; never guess or silently fall back.
        return str(getattr(settings, "MATIAS_API_PRODUCTION_BASE_URL", "") or "").strip().rstrip("/")
    return SANDBOX_URL


def get_default_token_endpoint(environment):
    return "/tokens"


def build_matias_url(base_url, endpoint):
    return f"{base_url.rstrip('/')}/{endpoint.lstrip('/')}"


def normalize_base_url(value):
    url = str(value or "").strip().rstrip("/")
    marker = "/api/ubl2.1"
    if marker in url:
        url = url[: url.find(marker) + len(marker)]
    return url


def get_cipher():
    raw_key = getattr(settings, "MATIAS_ENCRYPTION_KEY", "") or settings.SECRET_KEY
    digest = hashlib.sha256(raw_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(value):
    if not value:
        return ""
    return get_cipher().encrypt(value.encode("utf-8")).decode("utf-8")


def decrypt_secret(value):
    if not value:
        return ""
    return get_cipher().decrypt(value.encode("utf-8")).decode("utf-8")


def mask_token(token):
    if not token:
        return "Sin configurar"
    if len(token) <= 12:
        return f"{token[:3]}••••{token[-3:]}"
    return f"{token[:8]}••••••••{token[-4:]}"


def get_connection(environment=None):
    environment = environment if environment in dict(MatiasConnection.ENVIRONMENT_CHOICES) else MatiasConnection.ENVIRONMENT_SANDBOX
    name = "MATIAS_PRODUCTION" if environment == MatiasConnection.ENVIRONMENT_PRODUCTION else "MATIAS_SANDBOX"
    connection, _ = MatiasConnection.objects.get_or_create(
        environment=environment,
        defaults={"name": name, "base_url": get_default_url(environment), "token_generation_endpoint": get_default_token_endpoint(environment)},
    )
    if connection.name != name:
        connection.name = name
        connection.save(update_fields=["name"])
    return connection


def matias_request(connection, endpoint, *, method="GET", token=None, payload=None, timeout=None):
    if not connection.base_url:
        return {"ok": False, "status_code": 0, "headers": {}, "data": {}, "response_time_ms": 0, "error": "La URL productiva de MATIAS no está configurada.", "error_type": "CONFIGURATION_ERROR", "endpoint": endpoint, "url": "", "content_type": ""}
    url = build_matias_url(connection.base_url, endpoint)
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout or connection.timeout_seconds) as response:
            raw = response.read().decode("utf-8")
            content_type = response.headers.get("Content-Type", "")
            elapsed = int((time.perf_counter() - started) * 1000)
            data = json.loads(raw) if raw and "application/json" in content_type.lower() else {}
            return {
                "ok": 200 <= response.status < 300,
                "status_code": response.status,
                "headers": dict(response.headers.items()),
                "data": data,
                "response_time_ms": elapsed,
                "error": "",
                "endpoint": endpoint,
                "url": url,
                "content_type": content_type,
            }
    except urllib.error.HTTPError as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        raw = exc.read().decode("utf-8", errors="ignore")
        content_type = exc.headers.get("Content-Type", "") if exc.headers else ""
        data = {}
        if raw and "application/json" in content_type.lower():
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = {}
        return {"ok": False, "status_code": exc.code, "headers": dict(exc.headers.items()), "data": data, "response_time_ms": elapsed, "error": raw or str(exc), "endpoint": endpoint, "url": url, "content_type": content_type}
    except socket.timeout as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        return {"ok": False, "status_code": 0, "headers": {}, "data": {}, "response_time_ms": elapsed, "error": str(exc), "error_type": "TIMEOUT", "endpoint": endpoint, "url": url, "content_type": ""}
    except ssl.SSLError as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        return {"ok": False, "status_code": 0, "headers": {}, "data": {}, "response_time_ms": elapsed, "error": str(exc), "error_type": "SSL_ERROR", "endpoint": endpoint, "url": url, "content_type": ""}
    except Exception as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        return {"ok": False, "status_code": 0, "headers": {}, "data": {}, "response_time_ms": elapsed, "error": str(exc), "error_type": "API_UNAVAILABLE", "endpoint": endpoint, "url": url, "content_type": ""}


def get_records(data):
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []
    data_records = data.get("dataRecords")
    records = data_records.get("data") if isinstance(data_records, dict) else None
    if isinstance(records, list):
        return records
    for key in ("data", "customers", "results"):
        records = data.get(key)
        if isinstance(records, list):
            return records
        if isinstance(records, dict):
            nested = get_records(records)
            if nested:
                return nested
    return []


def has_data_records(data):
    if isinstance(data, list):
        return True
    if not isinstance(data, dict):
        return False
    data_records = data.get("dataRecords")
    if isinstance(data_records, dict) and isinstance(data_records.get("data"), list):
        return True
    for key in ("data", "customers", "results"):
        value = data.get(key)
        if isinstance(value, list):
            return True
        if isinstance(value, dict) and has_data_records(value):
            return True
    return False


def get_records_total(data):
    """Read the provider's paginated total without confusing it with page size."""
    if not isinstance(data, dict):
        return None
    records = data.get("dataRecords")
    if isinstance(records, dict):
        total = records.get("total")
        if isinstance(total, int) and not isinstance(total, bool):
            return total
    nested = data.get("data")
    return get_records_total(nested) if isinstance(nested, dict) else None


def response_success(data):
    return not isinstance(data, dict) or data.get("success", True) is True


def diagnostic(label, response, *, ok=None, detail=""):
    success = response["ok"] if ok is None else ok
    return {
        "label": label,
        "endpoint": response.get("endpoint", ""),
        "http_status": response.get("status_code") or None,
        "response_time_ms": response.get("response_time_ms"),
        "status": "success" if success else "error",
        "detail": detail or ("Correcto" if success else response.get("error") or "Error"),
    }


def sanitized_payload(value, depth=0):
    if depth > 2:
        return "..."
    if isinstance(value, dict):
        sanitized = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(secret in lowered for secret in ("token", "authorization", "password", "passphrase", "private_key", "secret", "certificate_file", "certificate_data")):
                sanitized[key] = "***"
            else:
                sanitized[key] = sanitized_payload(item, depth + 1)
        return sanitized
    if isinstance(value, list):
        return [sanitized_payload(item, depth + 1) for item in value[:3]]
    return value


def json_keys(value):
    return list(value.keys()) if isinstance(value, dict) else []


def extract_company(data):
    if isinstance(data, dict):
        records = data.get("dataRecords", {}).get("data") if isinstance(data.get("dataRecords"), dict) else None
        company = records[0] if isinstance(records, list) and records else records if isinstance(records, dict) else data.get("data") if isinstance(data.get("data"), dict) else data.get("company") if isinstance(data.get("company"), dict) else data
        return {
            "uuid": company.get("uuid") or company.get("company_uuid") or company.get("parent_company_uuid") or "",
            "id": str(company.get("id") or company.get("external_id") or company.get("company_id") or ""),
            "name": company.get("company_name") or company.get("name") or company.get("business_name") or company.get("legal_name") or "",
            "nit": str(company.get("dni") or company.get("nit") or company.get("identification_number") or ""),
            "email": company.get("email") or "",
            "status": str(company.get("status") or "active" if company.get("active") == 1 else "inactive" if company.get("active") == 0 else ""),
        }
    return {"uuid": "", "id": "", "name": "", "nit": "", "email": "", "status": ""}


def extract_user(data):
    if not isinstance(data, dict):
        return {"id": "", "email": ""}
    user = data.get("data") if isinstance(data.get("data"), dict) else data.get("user") if isinstance(data.get("user"), dict) else data
    return {"id": str(user.get("id") or user.get("uuid") or ""), "email": user.get("email") or ""}


def extract_membership(data):
    source = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data if isinstance(data, dict) else {}
    limit = source.get("limit")
    consumed = source.get("consumed")
    unlimited = source.get("is_unlimited") is True
    try:
        available = max(int(limit) - int(consumed), 0) if limit is not None and consumed is not None and not unlimited else None
    except (TypeError, ValueError):
        available = None
    assigned_quotas = source.get("assigned_quotas")
    daily_limit = source.get("daily_limit")
    summary = {
        key: source[key]
        for key in ("type", "plan_name", "is_unlimited", "valid_until", "limit", "consumed")
        if key in source
    }
    if isinstance(assigned_quotas, dict) and "total" in assigned_quotas:
        summary["assigned_quotas"] = {"total": assigned_quotas["total"]}
    if isinstance(daily_limit, dict):
        summary["daily_limit"] = {
            key: daily_limit[key]
            for key in ("limit", "consumed", "remaining", "next_reset")
            if key in daily_limit
        }
    return {
        "plan": source.get("plan_name") or "",
        # The documented summary has no status field: HTTP 200 means a summary
        # was returned, while no active/legacy membership is documented as 404.
        "status": "Resumen disponible",
        "expires_at": parse_matias_datetime(source.get("valid_until")),
        "documents_available": available,
        "documents_consumed": consumed,
        "company_limit": None,
        "is_unlimited": unlimited,
        # Keep only fields consumed by the UI; assigned_quotas.data contains
        # customer names and internal identifiers that the connection page
        # neither needs nor should expose.
        "raw": summary,
    }


def parse_matias_datetime(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value if timezone.is_aware(value) else timezone.make_aware(value)
    if isinstance(value, str):
        normalized = value.replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(normalized)
            return parsed if timezone.is_aware(parsed) else timezone.make_aware(parsed)
        except ValueError:
            return None
    return None


def extract_generated_pat(response_data):
    """Extract a one-time PAT from the documented and common API envelopes."""
    token_keys = {
        "token", "access_token", "accesstoken", "plain_text_token",
        "plaintexttoken", "personal_access_token", "personalaccesstoken",
    }

    def walk(value):
        if isinstance(value, dict):
            for key, candidate in value.items():
                if str(key).lower() in token_keys:
                    if isinstance(candidate, str) and candidate.strip():
                        return candidate.strip()
                    nested = walk(candidate)
                    if nested:
                        return nested
            for candidate in value.values():
                nested = walk(candidate)
                if nested:
                    return nested
        elif isinstance(value, list):
            for candidate in value:
                nested = walk(candidate)
                if nested:
                    return nested
        return ""

    return walk(response_data)


def response_key_paths(value, prefix=""):
    """Describe response fields for diagnostics without logging their values."""
    paths = []
    if isinstance(value, dict):
        for key, item in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            paths.append(path)
            if isinstance(item, (dict, list)):
                paths.extend(response_key_paths(item, path))
    elif isinstance(value, list) and value:
        paths.extend(response_key_paths(value[0], f"{prefix}[]"))
    return paths


def is_token_expired(connection):
    return bool(connection.encrypted_access_token and connection.token_expires_at and connection.token_expires_at <= timezone.now())


def run_connection_test(connection, request=None):
    token = decrypt_secret(connection.encrypted_access_token)
    now = timezone.now()
    results = []
    status = MatiasConnection.STATUS_TESTING
    operational = MatiasConnection.OP_PAT_REQUIRED if not token else MatiasConnection.OP_PAT_VALID
    last_error = ""
    response_time = None
    server_ok = False
    pat_ok = False
    company_ok = False
    uuid_ok = False
    multicompany_ok = False
    membership_ok = False
    environment_ok = True

    if not connection.enabled:
        status = MatiasConnection.STATUS_DISABLED
        operational = MatiasConnection.OP_INACTIVE
        last_error = "La integración está desactivada."
        results.append({"label": "Integración activa", "status": "warning", "detail": last_error})
    if not connection.base_url.startswith("https://"):
        status = MatiasConnection.STATUS_CONFIGURATION_ERROR
        operational = MatiasConnection.OP_PAT_REQUIRED
        last_error = "La URL base debe usar HTTPS."
        results.append({"label": "URL disponible", "status": "error", "detail": last_error})
    elif not urlparse(connection.base_url).netloc:
        status = MatiasConnection.STATUS_CONFIGURATION_ERROR
        last_error = "La URL base no es válida."
        results.append({"label": "URL disponible", "status": "error", "detail": last_error})

    if connection.base_url.startswith("https://"):
        catalog = matias_request(connection, "/countries")
        records = get_records(catalog["data"])
        server_ok = catalog["ok"] and response_success(catalog["data"]) and has_data_records(catalog["data"])
        response_time = catalog["response_time_ms"]
        results.append(diagnostic("Servidor", catalog, ok=server_ok, detail="Catálogo público /countries disponible." if server_ok else "No se pudo acceder a los catálogos de MATIAS."))
        if not server_ok:
            error_type = catalog.get("error_type")
            status = MatiasConnection.STATUS_TIMEOUT if error_type == "TIMEOUT" else MatiasConnection.STATUS_CONFIGURATION_ERROR if error_type == "SSL_ERROR" else MatiasConnection.STATUS_API_UNAVAILABLE
            last_error = catalog["error"] or "No se pudo acceder a MATIAS."

    if not connection.enabled:
        pass
    elif not token:
        status = MatiasConnection.STATUS_NOT_CONFIGURED
        operational = MatiasConnection.OP_PAT_REQUIRED
        last_error = "No hay Personal Access Token configurado."
        results.append({"label": "Autenticación", "endpoint": "/auth/user", "http_status": None, "response_time_ms": None, "status": "error", "detail": last_error})
    elif is_token_expired(connection):
        status = MatiasConnection.STATUS_AUTHENTICATION_ERROR
        operational = MatiasConnection.OP_TOKEN_EXPIRED
        last_error = "El PAT guardado venció según la fecha devuelta por MATIAS."
        results.append({"label": "Autenticación", "endpoint": "/auth/user", "http_status": None, "response_time_ms": None, "status": "error", "detail": last_error})
    else:
        auth = matias_request(connection, "/auth/user", token=token)
        pat_ok = auth["ok"] and response_success(auth["data"])
        if pat_ok:
            user = extract_user(auth["data"])
            connection.authenticated_user_id = user["id"]
            connection.authenticated_user_email = user["email"]
            connection.account_email = user["email"] or connection.account_email
            results.append(diagnostic("Autenticación", auth, detail=f"Usuario autenticado{': ' + user['email'] if user['email'] else '.'}"))
        else:
            status = MatiasConnection.STATUS_AUTHENTICATION_ERROR if auth["status_code"] in (401, 403) else MatiasConnection.STATUS_API_UNAVAILABLE
            last_error = auth["error"] or f"HTTP {auth['status_code']}"
            operational = MatiasConnection.OP_TOKEN_EXPIRED if "expired" in last_error.lower() or "venc" in last_error.lower() else MatiasConnection.OP_PAT_REQUIRED
            results.append(diagnostic("Autenticación", auth, ok=False, detail=last_error))

        company_response = matias_request(connection, "/company", token=token)
        if pat_ok and company_response["ok"]:
            company = extract_company(company_response["data"])
            connection.external_company_id = company["id"]
            connection.external_company_name = company["name"]
            connection.external_company_nit = company["nit"]
            connection.external_company_status = company["status"]
            connection.account_main_email = company["email"] or connection.account_email
            company_ok = bool(company["id"] or company["name"] or company["nit"] or company["uuid"])
            if company["uuid"]:
                connection.parent_company_uuid = company["uuid"]
            uuid_ok = bool(connection.parent_company_uuid)
            operational = MatiasConnection.OP_PARENT_UUID_REQUIRED if not uuid_ok else operational
            company_detail = company["name"] or "Empresa detectada." if company_ok else "No fue posible detectar el UUID automáticamente."
            company_result = diagnostic("Empresa", company_response, ok=company_ok, detail=company_detail)
            company_result["json_keys"] = json_keys(company_response["data"])
            company_result["payload_sanitized"] = sanitized_payload(company_response["data"])
            results.append(company_result)
        else:
            if pat_ok:
                operational = MatiasConnection.OP_ACCOUNT_NOT_DETECTED
                last_error = company_response["error"] or f"HTTP {company_response['status_code']}"
            results.append(diagnostic("Empresa", company_response, ok=False, detail=last_error or "Pendiente de PAT válido."))

        customers = matias_request(connection, "/company/customers", token=token)
        if pat_ok and customers["ok"] and response_success(customers["data"]) and has_data_records(customers["data"]):
            data = get_records(customers["data"])
            total = get_records_total(customers["data"])
            parent_nit = str(connection.external_company_nit or "").strip()
            parent_uuid = str(connection.parent_company_uuid or "").strip()
            linked = [
                item for item in data
                if not (
                    isinstance(item, dict)
                    and (
                        str(item.get("client_uuid") or item.get("uuid") or item.get("company_uuid") or "").strip() == parent_uuid
                        or (parent_nit and str(item.get("dni") or item.get("nit") or item.get("identification_number") or "").strip() == parent_nit)
                    )
                )
            ]
            excluded_from_page = len(data) - len(linked)
            connection.linked_companies_count = max(total - excluded_from_page, 0) if total is not None else len(linked)
            connection.multicompany_verified = True
            multicompany_ok = True
            operational = MatiasConnection.OP_MULTICOMPANY_VERIFIED
            results.append(diagnostic("Multiempresa", customers, detail=f"Listado de empresas cliente accesible: {len(linked)} empresa(s) en MATIAS."))
        else:
            connection.multicompany_verified = False
            if pat_ok:
                operational = MatiasConnection.OP_MULTICOMPANY_PENDING
                last_error = customers["error"] or f"HTTP {customers['status_code']}"
            results.append(diagnostic("Multiempresa", customers, ok=False, detail=last_error or "Pendiente de PAT válido."))

        membership = matias_request(connection, "/memberships/summary", token=token)
        if pat_ok and membership["ok"] and response_success(membership["data"]):
            summary = extract_membership(membership["data"])
            connection.membership_plan = summary["plan"]
            connection.membership_status = summary["status"]
            connection.membership_expires_at = summary["expires_at"]
            connection.membership_documents_available = summary["documents_available"]
            connection.membership_documents_consumed = summary["documents_consumed"]
            connection.membership_company_limit = None
            connection.membership_summary = summary["raw"]
            membership_ok = True
            membership_result = diagnostic("Membresía", membership, ok=membership_ok, detail=summary["plan"] or "Resumen de membresía consultado.")
            membership_result["json_keys"] = json_keys(membership["data"])
            membership_result["payload_sanitized"] = sanitized_payload(membership["data"])
            results.append(membership_result)
        else:
            if pat_ok:
                last_error = membership["error"] or f"HTTP {membership['status_code']}"
                if membership.get("status_code") == 404:
                    # MATIAS documents 404 as no active/legacy membership.
                    connection.membership_plan = ""
                    connection.membership_status = "Sin membresía activa"
                    connection.membership_expires_at = None
                    connection.membership_documents_available = None
                    connection.membership_documents_consumed = None
                    connection.membership_company_limit = None
                    connection.membership_summary = {}
                else:
                    connection.membership_status = (
                        "Consulta no disponible; se conservan datos anteriores"
                        if connection.membership_summary
                        else "Consulta no disponible"
                    )
            results.append(diagnostic("Membresía", membership, ok=False, detail=last_error or "Pendiente de PAT válido."))

        detected = (auth.get("headers", {}).get("X-MATIAS-Environment") or "").lower()
        connection.environment_detected = detected
        if (connection.environment == MatiasConnection.ENVIRONMENT_SANDBOX and detected != connection.environment) or (detected and detected != connection.environment):
            status = MatiasConnection.STATUS_ENVIRONMENT_MISMATCH
            environment_ok = False
            last_error = f"Ambiente detectado {detected or 'no informado'}, configurado {connection.environment}."
            results.append({"label": "Ambiente", "endpoint": "/auth/user", "http_status": auth.get("status_code"), "response_time_ms": auth.get("response_time_ms"), "status": "error", "detail": last_error})
        else:
            results.append({"label": "Ambiente", "endpoint": "/auth/user", "http_status": auth.get("status_code"), "response_time_ms": auth.get("response_time_ms"), "status": "success", "detail": detected or connection.environment})

    if not connection.enabled:
        status = MatiasConnection.STATUS_DISABLED
        operational = MatiasConnection.OP_INACTIVE
    elif status not in (MatiasConnection.STATUS_DISABLED, MatiasConnection.STATUS_NOT_CONFIGURED, MatiasConnection.STATUS_AUTHENTICATION_ERROR, MatiasConnection.STATUS_API_UNAVAILABLE, MatiasConnection.STATUS_TIMEOUT, MatiasConnection.STATUS_CONFIGURATION_ERROR, MatiasConnection.STATUS_ENVIRONMENT_MISMATCH):
        status = MatiasConnection.STATUS_CONNECTED if server_ok and pat_ok else MatiasConnection.STATUS_AUTHENTICATION_ERROR
    technical_connected = server_ok and environment_ok and pat_ok
    if connection.enabled and technical_connected:
        status = MatiasConnection.STATUS_CONNECTED
    if connection.enabled and technical_connected and uuid_ok and multicompany_ok and membership_ok and connection.catalogs_status == MatiasConnection.CATALOGS_SYNCED:
        operational = MatiasConnection.OP_READY
    elif connection.enabled and technical_connected and not uuid_ok:
        operational = MatiasConnection.OP_PARENT_UUID_REQUIRED
    elif connection.catalogs_status == MatiasConnection.CATALOGS_PARTIAL:
        operational = MatiasConnection.OP_CATALOGS_PARTIAL
    elif connection.catalogs_status != MatiasConnection.CATALOGS_SYNCED and operational in (MatiasConnection.OP_MULTICOMPANY_VERIFIED, MatiasConnection.OP_PAT_VALID):
        operational = MatiasConnection.OP_CATALOGS_PENDING

    connection.connection_status = status
    connection.operational_status = operational
    connection.last_test_at = now
    connection.last_response_time_ms = response_time
    connection.last_test_results = results
    if status == MatiasConnection.STATUS_CONNECTED:
        connection.last_success_at = now
        connection.last_error_code = ""
        connection.last_error_message = ""
    elif last_error:
        connection.last_error_at = now
        connection.last_error_code = status
        connection.last_error_message = last_error
    connection.save()

    write_audit_log(
        request=request,
        action="matias_conexion_probada",
        entity="MatiasConnection",
        entity_id=connection.id,
        status=AuditLog.STATUS_SUCCESS if status == MatiasConnection.STATUS_CONNECTED else AuditLog.STATUS_ERROR,
        message="Prueba de conexión MATIAS ejecutada.",
        error_message=connection.last_error_message,
        metadata={"connection_status": status, "operational_status": operational, "environment": connection.environment, "diagnostics": results},
    )
    return connection


def sync_catalogs(connection, request=None):
    details = []
    synced = 0
    attempted_at = timezone.now()
    if not connection.base_url.startswith("https://"):
        connection.catalogs_status = MatiasConnection.CATALOGS_ERROR
        connection.catalogs_last_attempt_at = attempted_at
        connection.last_error_at = attempted_at
        connection.last_error_code = "CATALOGS_UNAVAILABLE"
        connection.last_error_message = "No se pudo acceder a los catálogos de MATIAS."
        connection.save()
        write_audit_log(request=request, action="matias_catalogos_error", entity="MatiasConnection", entity_id=connection.id, status=AuditLog.STATUS_ERROR, message="Sincronización de catálogos fallida.", error_message=connection.last_error_message)
        return connection

    for endpoint, label in CATALOG_ENDPOINTS:
        response = matias_request(connection, f"/{endpoint}")
        data = get_records(response["data"])
        valid = response["ok"] and response_success(response["data"]) and has_data_records(response["data"])
        count = len(data) if isinstance(data, list) else None
        valid = valid and count is not None and count > 0
        item_status = "Sincronizado" if valid else "Error"
        if valid:
            synced += 1
        sync, _ = MatiasCatalogSync.objects.get_or_create(connection=connection, endpoint=f"/{endpoint}", defaults={"catalog_name": label})
        sync.catalog_name = label
        sync.status = MatiasConnection.CATALOGS_SYNCED if valid else MatiasConnection.CATALOGS_ERROR
        sync.last_attempt_at = attempted_at
        if valid:
            sync.records_count = count
            sync.catalog_data = data
            sync.last_success_at = attempted_at
            sync.error_message = ""
        else:
            sync.error_message = response["error"] or ("El catálogo respondió sin registros." if count == 0 else "Respuesta de catálogo inválida.")
        sync.http_status = response["status_code"] or None
        sync.response_time_ms = response["response_time_ms"]
        sync.save()
        details.append({"endpoint": f"/{endpoint}", "name": label, "records": sync.records_count, "status": item_status, "last_attempt_at": attempted_at.isoformat(), "last_synced_at": sync.last_success_at.isoformat() if sync.last_success_at else "", "http_status": sync.http_status, "response_time_ms": sync.response_time_ms, "error": "" if valid else sync.error_message})

    connection.catalogs_total_count = len(CATALOG_ENDPOINTS)
    connection.catalogs_synced_count = synced
    connection.catalogs_status = MatiasConnection.CATALOGS_SYNCED if synced == len(CATALOG_ENDPOINTS) else MatiasConnection.CATALOGS_PARTIAL if synced else MatiasConnection.CATALOGS_ERROR
    connection.catalogs_last_attempt_at = attempted_at
    if connection.catalogs_status == MatiasConnection.CATALOGS_SYNCED:
        connection.catalogs_last_synced_at = attempted_at
    connection.catalogs_detail = details
    if connection.catalogs_status == MatiasConnection.CATALOGS_ERROR:
        connection.last_error_at = timezone.now()
        connection.last_error_code = "CATALOGS_UNAVAILABLE"
        connection.last_error_message = "No se pudo acceder a los catálogos de MATIAS."
    if connection.catalogs_status == MatiasConnection.CATALOGS_SYNCED and connection.connection_status == MatiasConnection.STATUS_CONNECTED and connection.multicompany_verified:
        connection.operational_status = MatiasConnection.OP_READY
    connection.save()
    write_audit_log(request=request, action="matias_catalogos_sincronizados", entity="MatiasConnection", entity_id=connection.id, status=AuditLog.STATUS_SUCCESS if connection.catalogs_status == MatiasConnection.CATALOGS_SYNCED else AuditLog.STATUS_WARNING, message=f"Catálogos sincronizados: {synced}/{len(CATALOG_ENDPOINTS)}.", metadata={"synced": synced, "total": len(CATALOG_ENDPOINTS)})
    return connection


def store_validated_pat(connection, pat, *, token_name="", token_external_id="", token_expires_at=None, token_created_at=None, account_email="", request=None):
    auth = matias_request(connection, "/auth/user", token=pat)
    if not auth["ok"] or not response_success(auth["data"]):
        write_audit_log(request=request, action="matias_pat_validacion_fallida", entity="MatiasConnection", entity_id=connection.id, status=AuditLog.STATUS_ERROR, message="PAT de MATIAS rechazado; se conservó el token anterior.", error_message=auth["error"] or f"HTTP {auth['status_code']}")
        raise ValueError("MATIAS rechazó el PAT. Se conservó el token anterior.")
    user = extract_user(auth["data"])
    connection.encrypted_access_token = encrypt_secret(pat)
    connection.token_name = token_name or connection.token_name
    connection.token_external_id = token_external_id or connection.token_external_id
    connection.token_expires_at = token_expires_at
    connection.token_created_at = token_created_at or timezone.now()
    connection.authenticated_user_id = user["id"]
    connection.authenticated_user_email = user["email"]
    connection.account_email = user["email"] or account_email or connection.account_email
    connection.connection_status = MatiasConnection.STATUS_CONNECTED
    connection.operational_status = MatiasConnection.OP_PAT_VALID
    connection.last_error_code = ""
    connection.last_error_message = ""
    connection.save()
    return connection


def generate_pat(connection, *, email, password, token_name, description, expires_in_days, request=None):
    access_token = None
    try:
        login = matias_request(connection, "/auth/login", method="POST", payload={"email": email, "password": password, "remember_me": 0})
        if not login["ok"]:
            write_audit_log(request=request, action="matias_pat_login_fallido", entity="MatiasConnection", entity_id=connection.id, status=AuditLog.STATUS_ERROR, message="No se pudo iniciar sesión en MATIAS para generar PAT.", error_message=login["error"] or f"HTTP {login['status_code']}", metadata={"email": email})
            raise ValueError("No se pudo iniciar sesión en MATIAS para generar el PAT.")

        access_token = login["data"].get("access_token") or login["data"].get("token")
        if not access_token:
            raise ValueError("MATIAS no retornó access_token temporal.")

        endpoint = connection.token_generation_endpoint or get_default_token_endpoint(connection.environment)
        token_response = matias_request(connection, endpoint, method="POST", token=access_token, payload={"name": token_name, "description": description, "expires_in_days": expires_in_days})
        metadata = {
            "stage": "PAT_CREATION",
            "external_method": "POST",
            "external_url": token_response.get("url"),
            "external_http_status": token_response.get("status_code"),
            "external_content_type": token_response.get("content_type"),
            "environment": connection.environment,
        }
        if token_response["status_code"] == 404:
            connection.connection_status = MatiasConnection.STATUS_CONFIGURATION_ERROR
            connection.operational_status = MatiasConnection.OP_PAT_ENDPOINT_NOT_FOUND
            connection.last_error_at = timezone.now()
            connection.last_error_code = "PAT_ENDPOINT_NOT_FOUND"
            connection.last_error_message = "MATIAS aceptó las credenciales, pero el endpoint configurado para crear el PAT no existe. Verifique la ruta /tokens."
            connection.save(update_fields=["connection_status", "operational_status", "last_error_at", "last_error_code", "last_error_message"])
            write_audit_log(request=request, action="matias_pat_generacion_fallida", entity="MatiasConnection", entity_id=connection.id, status=AuditLog.STATUS_ERROR, message="No se pudo crear el PAT en MATIAS.", error_message=connection.last_error_message, metadata={**metadata, "error_code": "PAT_ENDPOINT_NOT_FOUND"})
            raise ValueError(connection.last_error_message)
        if "application/json" not in str(token_response.get("content_type", "")).lower():
            write_audit_log(request=request, action="matias_pat_generacion_fallida", entity="MatiasConnection", entity_id=connection.id, status=AuditLog.STATUS_ERROR, message="MATIAS devolvió una respuesta no JSON al crear el PAT.", error_message=f"HTTP {token_response['status_code']}; content_type={token_response.get('content_type')}", metadata={**metadata, "error_code": "PAT_NON_JSON_RESPONSE"})
            raise ValueError("MATIAS devolvió una respuesta no JSON al crear el PAT.")
        if token_response["status_code"] != 201:
            message = token_response["data"].get("message") if isinstance(token_response["data"], dict) else ""
            errors = token_response["data"].get("errors") if isinstance(token_response["data"], dict) else {}
            name_error = errors.get("name") if isinstance(errors, dict) else None
            if token_response["status_code"] in (400, 422) and ("name" in str(errors).lower() or "name" in str(message).lower()):
                connection.connection_status = MatiasConnection.STATUS_CONNECTED
                connection.operational_status = MatiasConnection.OP_PAT_VALIDATION_ERROR
                connection.last_error_at = timezone.now()
                connection.last_error_code = "INVALID_TOKEN_NAME"
                connection.last_error_message = "El nombre del token solo puede contener letras sin tilde, números, espacios, guiones, guiones bajos y puntos."
                connection.save(update_fields=["connection_status", "operational_status", "last_error_at", "last_error_code", "last_error_message"])
                write_audit_log(request=request, action="matias_pat_generacion_fallida", entity="MatiasConnection", entity_id=connection.id, status=AuditLog.STATUS_ERROR, message="MATIAS rechazó el nombre del PAT.", error_message=connection.last_error_message, metadata={**metadata, "error_code": "INVALID_TOKEN_NAME", "external_message": message, "external_errors": {"name": name_error} if name_error else {}})
                raise ValueError(connection.last_error_message)
            write_audit_log(request=request, action="matias_pat_generacion_fallida", entity="MatiasConnection", entity_id=connection.id, status=AuditLog.STATUS_ERROR, message="MATIAS no pudo crear el PAT.", error_message=message or f"HTTP {token_response['status_code']}", metadata={**metadata, "error_code": "PAT_CREATION_FAILED"})
            raise ValueError(message or "MATIAS no pudo crear el PAT.")

        response_data = token_response["data"]
        data = response_data.get("data") if isinstance(response_data, dict) and isinstance(response_data.get("data"), dict) else response_data
        pat = extract_generated_pat(response_data)
        if not pat:
            response_keys = response_key_paths(response_data)
            write_audit_log(request=request, action="matias_pat_generacion_fallida", entity="MatiasConnection", entity_id=connection.id, status=AuditLog.STATUS_ERROR, message="MATIAS respondió al crear el PAT sin entregar un token utilizable.", error_message="Respuesta exitosa sin campo de token reconocido.", metadata={**metadata, "error_code": "PAT_ACCESS_TOKEN_MISSING", "response_keys": response_keys})
            shape = ", ".join(response_keys[:20]) or "sin campos reconocibles"
            raise ValueError(f"MATIAS confirmó la creación, pero no entregó el PAT en un formato reconocible. Campos recibidos: {shape}. No se guardó ningún token.")

        connection = store_validated_pat(
            connection,
            pat,
            token_name=data.get("name") or token_name,
            token_external_id=str(data.get("token_id") or data.get("id") or ""),
            token_expires_at=parse_matias_datetime(data.get("expires_at") or data.get("expiresAt") or data.get("expiration_date") or data.get("valid_until")),
            token_created_at=parse_matias_datetime(data.get("created_at") or data.get("createdAt")) or timezone.now(),
            account_email=email,
            request=request,
        )
        write_audit_log(request=request, action="matias_pat_generado", entity="MatiasConnection", entity_id=connection.id, status=AuditLog.STATUS_SUCCESS, message="PAT de MATIAS generado, validado y guardado cifrado.", metadata={"email": email, "token_name": token_name, "environment": connection.environment})
        return connection
    finally:
        if access_token:
            matias_request(connection, "/auth/logout", token=access_token)
        password = None
        access_token = None


def revoke_current_pat(connection, request=None):
    token = decrypt_secret(connection.encrypted_access_token)
    if not token:
        raise ValueError("No hay un PAT configurado para revocar.")
    if not connection.token_external_id:
        token_list = matias_request(connection, "/tokens", token=token)
        candidates = get_records(token_list.get("data"))
        if not token_list.get("ok") or not response_success(token_list.get("data")):
            raise ValueError("MATIAS no permitió consultar los tokens para identificar cuál revocar. Revísalo desde el portal de MATIAS.")

        named = [
            item for item in candidates
            if isinstance(item, dict)
            and item.get("id")
            and str(item.get("name") or "").strip() == connection.token_name.strip()
        ]
        reference = connection.token_expires_at or connection.token_created_at
        if reference:
            field = "expires_at" if connection.token_expires_at else "created_at"
            reference_time = reference.timestamp()
            named = [
                item for item in named
                if (candidate_time := parse_matias_datetime(item.get(field)))
                and abs(candidate_time.timestamp() - reference_time) <= 300
            ]
        if len(named) != 1:
            raise ValueError("No fue posible identificar de forma única el PAT actual en MATIAS. Por seguridad, revócalo desde el portal de MATIAS.")
        connection.token_external_id = str(named[0]["id"])
        connection.save(update_fields=["token_external_id", "updated_at"])
    response = matias_request(connection, f"/tokens/{connection.token_external_id}", method="DELETE", token=token)
    if not response["ok"]:
        write_audit_log(request=request, action="matias_pat_revocacion_error", entity="MatiasConnection", entity_id=connection.id, status=AuditLog.STATUS_ERROR, message="No se pudo revocar el PAT actual.", error_message=response["error"] or f"HTTP {response['status_code']}")
        raise ValueError("No se pudo revocar el PAT actual en MATIAS.")
    connection.encrypted_access_token = ""
    connection.token_external_id = ""
    connection.token_expires_at = None
    connection.token_created_at = None
    connection.connection_status = MatiasConnection.STATUS_NOT_CONFIGURED
    connection.operational_status = MatiasConnection.OP_PAT_REQUIRED
    connection.save()
    write_audit_log(request=request, action="matias_pat_revocado", entity="MatiasConnection", entity_id=connection.id, status=AuditLog.STATUS_SUCCESS, message="PAT actual revocado en MATIAS.", metadata={"environment": connection.environment})
    return connection


DOCUMENT_ENDPOINTS = {
    "invoice": "/invoice", "credit_note": "/notes/credit", "debit_note": "/notes/debit",
    "pos": "/invoice", "support_document": "/ds/document",
    "support_adjustment_note": "/ds/adjustment-note", "payroll": "/ep/payroll",
    "payroll_replace": "/ep/payroll/replace", "payroll_delete": "/ep/payroll/delete",
}


def dian_acceptance(response_data):
    """MATIAS HTTP success is not fiscal acceptance; only DIAN's exact flags count."""
    response = response_data.get("response") if isinstance(response_data, dict) else None
    return bool(
        isinstance(response, dict)
        and response.get("IsValid") == "true"
        and str(response.get("StatusCode", "")) == "00"
    )


def validate_preparation_payload(document_type, payload):
    if not getattr(settings, "MATIAS_SANDBOX_DOCUMENT_SCHEMA_VERIFIED", False):
        raise ValueError("Preparación bloqueada: falta verificar el esquema UBL y los endpoints de este documento con MATIAS/DIAN.")
    if document_type.startswith("payroll"):
        raise ValueError("La preparación de nómina está bloqueada hasta validar el esquema UBL de nómina con MATIAS/DIAN.")
    required_fields = {"type_document_id", "payments", "lines", "legal_monetary_totals"}
    missing_fields = sorted(required_fields - payload.keys())
    if missing_fields:
        raise ValueError("Payload DIAN incompleto. Faltan campos obligatorios: " + ", ".join(missing_fields))
    if not isinstance(payload.get("lines"), list) or not payload["lines"]:
        raise ValueError("El payload DIAN requiere al menos una línea de detalle válida.")
    if not isinstance(payload.get("payments"), list) or not payload["payments"]:
        raise ValueError("El payload DIAN requiere al menos un medio de pago válido.")


def require_paid_subscription_access(subscription, *, at, company, module):
    if not subscription.has_paid_access_at(at=at, company=company, module=module):
        raise ValueError("La suscripción no tiene cobertura de pago vigente para esta empresa y módulo.")


def prepare_document_operation(*, company_id, idempotency_key, document_type, payload,
                               client_uuid, document_number="", document_uuid=None, created_by=None):
    """Persist an emission intent after checks; never calls an emission endpoint."""
    from apps.billing.models import DocumentConsumptionRule, SubscriptionModuleBalance
    from apps.billing.services import check_provider_transmission_capacity
    from apps.billing.services import require_valid_certificate
    from apps.companies.models import Company, CompanyProviderLink
    from apps.subscriptions.models import Subscription

    if document_type not in DOCUMENT_ENDPOINTS:
        raise ValueError("Tipo de documento no habilitado para preparación.")
    connection = get_connection(MatiasConnection.ENVIRONMENT_SANDBOX)
    if (connection.environment != MatiasConnection.ENVIRONMENT_SANDBOX
            or normalize_base_url(connection.base_url) != SANDBOX_URL):
        raise ValueError("La preparación está limitada al host oficial Sandbox de MATIAS.")
    if not connection.enabled or not connection.encrypted_access_token or is_token_expired(connection):
        raise ValueError("Se requiere una conexión Sandbox activa con PAT vigente.")
    company = Company.objects.filter(pk=company_id, environment="sandbox").first()
    if not company:
        raise ValueError("La empresa indicada no existe en Sandbox.")
    if company.local_status != Company.LOCAL_ACTIVE or company.archived_at:
        raise ValueError("La empresa está inactiva o archivada; actívala antes de preparar documentos.")
    if company.onboarding_status != Company.ONBOARDING_READY_TO_INVOICE:
        raise ValueError("La empresa no ha completado el alistamiento DIAN para facturar.")
    link = CompanyProviderLink.objects.filter(
        company=company, provider=CompanyProviderLink.PROVIDER_MATIAS,
        environment=CompanyProviderLink.ENVIRONMENT_SANDBOX,
        provider_status=CompanyProviderLink.STATUS_REGISTERED,
        enabled_in_provider=True,
    ).exclude(matias_client_uuid="").first()
    if not link:
        raise ValueError("La empresa no tiene vínculo MATIAS Sandbox activo con client_uuid.")
    if not client_uuid or client_uuid != link.matias_client_uuid:
        raise ValueError("El client_uuid enviado no corresponde al vínculo MATIAS Sandbox de esta empresa.")

    existing = MatiasDocumentOperation.objects.filter(company=company, idempotency_key=idempotency_key).first()
    if existing:
        if (existing.document_type != document_type or existing.request_payload != payload
                or existing.document_number != document_number or existing.document_uuid != document_uuid):
            raise ValueError("La clave de idempotencia ya se usó con un documento distinto.")
        return existing, False

    module = "payroll" if document_type.startswith("payroll") else "invoicing"
    now = timezone.now()
    balance = SubscriptionModuleBalance.objects.filter(
        company=company, tenant_id=company.tenant_id, module=module,
        status=SubscriptionModuleBalance.Status.ACTIVE,
        period_starts_at__lte=now, period_ends_at__gt=now,
        subscription__status__in=(Subscription.Status.ACTIVE, Subscription.Status.TRIALING),
        subscription__current_period_start__lte=now,
        subscription__current_period_end__gt=now,
    ).select_related("subscription").order_by("period_ends_at").first()
    if not company.tenant_id or not balance or balance.remaining_documents < 1:
        raise ValueError("No existe suscripción y cupo vigente para la empresa y tipo de documento.")
    subscription = balance.subscription
    require_paid_subscription_access(subscription, at=now, company=company, module=module)
    permissions = subscription.effective_permissions
    permission_keys = ("payroll", "electronic_payroll") if module == "payroll" else ("invoicing", "electronic_invoicing")
    if not any(permissions.get(key) is True for key in permission_keys):
        raise ValueError("La suscripción vigente no incluye permiso para este módulo.")
    if balance.company_nit_snapshot != company.nit or balance.tenant_id != company.tenant_id:
        raise ValueError("El saldo vigente no corresponde al NIT y tenant de la empresa.")
    # Until MATIAS publishes a verifiable UBL contract for every supported type,
    # only a narrow, explicit minimum shape can be accepted; no emission occurs here.
    validate_preparation_payload(document_type, payload)
    if module == "invoicing":
        require_valid_certificate(tenant_id=company.tenant_id, nit=company.nit)
    rule = DocumentConsumptionRule.objects.filter(document_type=document_type, confirmed_with_provider=True).first()
    if not rule:
        raise ValueError("El consumo de este tipo aún no está confirmado por MATIAS; preparación bloqueada.")
    check_provider_transmission_capacity(1)

    try:
        with transaction.atomic():
            operation, created = MatiasDocumentOperation.objects.get_or_create(
                company=company, idempotency_key=idempotency_key,
                defaults={
                    "provider_link": link, "balance": balance,
                    "created_by": created_by,
                    "document_type": document_type, "endpoint": DOCUMENT_ENDPOINTS[document_type],
                    "document_number": document_number, "document_uuid": document_uuid,
                    "request_payload": payload, "status": MatiasDocumentOperation.STATUS_PREPARED,
                },
            )
    except IntegrityError:
        operation = MatiasDocumentOperation.objects.get(company=company, idempotency_key=idempotency_key)
        created = False
    if not created and (
        operation.document_type != document_type or operation.request_payload != payload
        or operation.document_number != document_number or operation.document_uuid != document_uuid
    ):
        raise ValueError("La clave de idempotencia ya se usó con un documento distinto.")
    return operation, created


def query_document_operation(operation, *, client_uuid):
    """Sandbox-only document lookup; does not re-send or retry emission."""
    connection = get_connection(MatiasConnection.ENVIRONMENT_SANDBOX)
    if (connection.environment != MatiasConnection.ENVIRONMENT_SANDBOX
            or normalize_base_url(connection.base_url) != SANDBOX_URL):
        raise ValueError("Las consultas de documentos están limitadas al host oficial Sandbox.")
    if not connection.enabled or not connection.encrypted_access_token or is_token_expired(connection):
        raise ValueError("Se requiere una conexión Sandbox activa con PAT vigente para consultar.")
    from apps.companies.models import CompanyProviderLink
    link = operation.provider_link
    if (link.provider != CompanyProviderLink.PROVIDER_MATIAS
            or link.environment != CompanyProviderLink.ENVIRONMENT_SANDBOX
            or link.provider_status != CompanyProviderLink.STATUS_REGISTERED
            or not link.enabled_in_provider or not link.matias_client_uuid):
        raise ValueError("El vínculo MATIAS Sandbox está inactivo o no tiene client_uuid.")
    if link.company.environment != CompanyProviderLink.ENVIRONMENT_SANDBOX:
        raise ValueError("La operación no pertenece a una empresa configurada en Sandbox.")
    if not client_uuid or client_uuid != link.matias_client_uuid:
        raise ValueError("El client_uuid enviado no corresponde al vínculo MATIAS Sandbox de esta operación.")
    lookup_uuid = operation.matias_uuid or (str(operation.document_uuid) if operation.document_uuid else "")
    if not lookup_uuid:
        raise ValueError("La operación aún no tiene UUID consultable; no se transmite ni reintenta automáticamente.")
    if operation.status in (MatiasDocumentOperation.STATUS_ACCEPTED, MatiasDocumentOperation.STATUS_REJECTED):
        return {"ok": True, "status_code": 200, "data": operation.response_payload, "already_final": True}
    token = decrypt_secret(connection.encrypted_access_token)
    endpoint = f"/documents/{lookup_uuid}?{urlencode({'client_uuid': client_uuid})}"
    response = matias_request(connection, endpoint, token=token)
    if response.get("ok") and response_success(response.get("data")):
        data = response["data"]
        record = data.get("dataRecord") if isinstance(data, dict) else None
        if isinstance(record, dict):
            nested = record.get("shipping_history") if isinstance(record.get("shipping_history"), dict) else record
            operation.matias_uuid = str(nested.get("uuid") or operation.matias_uuid)
            operation.dian_document_key = str(nested.get("XmlDocumentKey") or nested.get("document_key") or operation.dian_document_key)
            # Query payloads may include MATIAS HTTP success but no DIAN decision.
            # Treat only the exact documented DIAN response tuple as definitive.
            fiscal_response = nested.get("response") if isinstance(nested.get("response"), dict) else None
            if fiscal_response and dian_acceptance({"response": fiscal_response}):
                persist_dian_response(operation, nested)
            elif fiscal_response and fiscal_response.get("IsValid") == "false" and str(fiscal_response.get("StatusCode", "")) not in ("", "00"):
                persist_dian_response(operation, nested)
            else:
                operation.status = MatiasDocumentOperation.STATUS_PENDING_QUERY
                operation.dian_status = str((fiscal_response or {}).get("StatusCode") or nested.get("validation_state") or "PENDING")
                operation.response_payload = sanitized_payload(data)
                operation.save(update_fields=["matias_uuid", "dian_document_key", "status", "dian_status", "response_payload", "updated_at"])
        else:
            operation.status = MatiasDocumentOperation.STATUS_PENDING_QUERY
            operation.response_payload = sanitized_payload(response.get("data", {}))
            operation.save(update_fields=["status", "response_payload", "updated_at"])
    else:
        error_data = response.get("data") if isinstance(response.get("data"), dict) else {}
        operation.status = MatiasDocumentOperation.STATUS_PENDING_QUERY
        operation.last_error_code = str(response.get("error_type") or error_data.get("code") or response.get("status_code") or "QUERY_UNAVAILABLE")
        operation.last_error_message = "La consulta no confirmó el estado. No se reenvía ni se genera otro consecutivo."
        operation.response_payload = sanitized_payload(error_data)
        operation.save(update_fields=["status", "last_error_code", "last_error_message", "response_payload", "updated_at"])
    return response


@transaction.atomic
def persist_dian_response(operation, response_data):
    """Persist DIAN status; hand consumption to billing only for exact acceptance."""
    from apps.billing.services import record_verified_dian_usage

    safe_response = sanitized_payload(response_data)
    if dian_acceptance(response_data):
        record_verified_dian_usage(operation_id=operation.pk, dian_response=response_data)
        fiscal_response = response_data.get("response") or {}
        operation.status = MatiasDocumentOperation.STATUS_ACCEPTED
        operation.dian_status = "ACCEPTED"
        operation.dian_document_key = str(
            fiscal_response.get("XmlDocumentKey") or response_data.get("XmlDocumentKey") or ""
        )
        operation.matias_uuid = str(response_data.get("uuid") or operation.matias_uuid)
        operation.last_error_code = ""
        operation.last_error_message = ""
    elif isinstance(response_data, dict) and isinstance(response_data.get("response"), dict) and response_data["response"].get("IsValid") == "false" and str(response_data["response"].get("StatusCode", "")) not in ("", "00"):
        operation.status = MatiasDocumentOperation.STATUS_REJECTED
        operation.dian_status = str((response_data.get("response") or {}).get("StatusCode") or "REJECTED")
        operation.last_error_code = str((response_data or {}).get("code") or "DIAN_REJECTED")
        fiscal_response = response_data.get("response") if isinstance(response_data, dict) else {}
        operation.last_error_message = str(
            (fiscal_response or {}).get("StatusMessage")
            or (fiscal_response or {}).get("StatusDescription")
            or response_data.get("message", "La DIAN no confirmó aceptación.")
        )
    else:
        operation.status = MatiasDocumentOperation.STATUS_PENDING_QUERY
        operation.dian_status = "PENDING"
        operation.last_error_code = "DIAN_ACCEPTANCE_UNCONFIRMED"
        operation.last_error_message = "MATIAS no devolvió una aceptación DIAN inequívoca. El documento queda pendiente de consulta y no consume cupo."
    operation.response_payload = safe_response
    operation.save()
    return operation
