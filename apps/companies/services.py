import json
import socket
import struct
import time

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import User
from apps.tenants.models import Tenant, TenantUser
from apps.audit.models import AuditLog
from apps.audit.services import write_audit_log
from apps.dian.matias_service import decrypt_secret, get_connection, get_records, has_data_records, matias_request, response_success, sanitized_payload
from apps.dian.models import MatiasConnection

from .models import Company, CompanyProviderLink, CompanySyncAttempt


class CompanyValidationError(ValueError):
    pass


class CompanyRestoreConfirmationRequired(CompanyValidationError):
    def __init__(self, *, existing_name="", existing_email="", existing_nit="", in_matias=False, matias_disabled=False, in_nuvvi_archived=False):
        self.payload = {
            "code": "RESTORE_CONFIRMATION_REQUIRED",
            "detail": f"Ya existe un cliente registrado ({existing_name or existing_email}) con este correo o identificación. ¿Deseas restaurarlo y actualizar sus datos?",
            "existing_name": existing_name,
            "existing_email": existing_email,
            "existing_nit": existing_nit,
            "in_matias": in_matias,
            "matias_disabled": matias_disabled,
            "in_nuvvi_archived": in_nuvvi_archived,
        }
        super().__init__(self.payload["detail"])


def normalize_nit(value):
    return "".join(ch for ch in str(value or "").strip().upper() if ch.isalnum())


def calculate_nit_verification_digit(value):
    number = "".join(ch for ch in str(value or "") if ch.isdigit())
    if not number or len(number) > 15:
        return ""
    weights = [71, 67, 59, 53, 47, 43, 41, 37, 29, 23, 19, 17, 13, 7, 3]
    total = sum(int(digit) * weight for digit, weight in zip(number.zfill(15), weights))
    remainder = total % 11
    return str(remainder if remainder in (0, 1) else 11 - remainder)


def normalize_email(value):
    return str(value or "").strip().lower()


_RESERVED_EMAIL_DOMAINS = {
    "example.com",
    "example.org",
    "example.net",
    "localhost",
}
_RESERVED_EMAIL_TLDS = ("example", "test", "invalid", "localhost", "local")


def _query_mx_records(domain):
    """Query DNS MX records via UDP (type 15). Returns True/False, or None if DNS is unreachable."""
    labels = [part.encode("idna") for part in domain.split(".") if part]
    if not labels:
        return False
    qname = b"".join(struct.pack("!B", len(label)) + label for label in labels) + b"\x00"
    header = struct.pack("!HHHHHH", 0x4E56, 0x0100, 1, 0, 0, 0)
    packet = header + qname + struct.pack("!HH", 15, 1)  # QTYPE=MX(15), QCLASS=IN(1)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(2.0)
            sock.sendto(packet, ("8.8.8.8", 53))
            response, _ = sock.recvfrom(512)
        if len(response) < 12:
            return None
        _, flags, _, ancount, _, _ = struct.unpack("!HHHHHH", response[:12])
        rcode = flags & 0x0F
        if rcode == 3 or ancount == 0:  # NXDOMAIN or no MX answers
            return False
        # Verify it's not a Null MX (RFC 7505: preference=0, exchange=root '.')
        offset = 12 + len(qname) + 4
        if offset + 12 <= len(response):
            # Skip compressed/uncompressed name
            if (response[offset] & 0xC0) == 0xC0:
                offset += 2
            else:
                while offset < len(response) and response[offset] != 0:
                    offset += 1 + response[offset]
                offset += 1
            if offset + 10 <= len(response):
                rtype, _, _, rdlength = struct.unpack("!HHIH", response[offset : offset + 10])
                rdata_start = offset + 10
                if ancount == 1 and rtype == 15 and rdlength == 3 and rdata_start + 3 <= len(response):
                    pref = struct.unpack("!H", response[rdata_start : rdata_start + 2])[0]
                    if pref == 0 and response[rdata_start + 2] == 0:
                        return False
        return True
    except OSError:
        return None


def has_valid_email_domain(email):
    normalized = normalize_email(email)
    if "@" not in normalized:
        return False
    domain = normalized.rsplit("@", 1)[1].strip().rstrip(".")
    if not domain or "." not in domain:
        return False
    tld = domain.rsplit(".", 1)[-1]
    if domain in _RESERVED_EMAIL_DOMAINS or tld in _RESERVED_EMAIL_TLDS:
        return False
    mx_result = _query_mx_records(domain)
    if mx_result is not None:
        return mx_result
    try:
        socket.getaddrinfo(domain, None)
        return True
    except OSError:
        return False


def unique_company_username(email):
    base = normalize_email(email).split("@")[0] or "empresa"
    base = "".join(ch for ch in base if ch.isalnum() or ch in "._-")[:40] or "empresa"
    username = base
    suffix = 1
    while User.objects.filter(username__iexact=username).exists():
        suffix += 1
        username = f"{base}.{suffix}"
    return username


def user_identification_type_from_matias(data):
    code = str(data.get("identity_document_code") or "").strip()
    name = str(data.get("identity_document_name") or "").lower()
    if code == "31" or "nit" in name:
        return User.IDENTIFICATION_NIT
    if code == "22" or "extranjer" in name:
        return User.IDENTIFICATION_CE
    if "pasaporte" in name or "passport" in name:
        return User.IDENTIFICATION_PASSPORT
    return User.IDENTIFICATION_CC


def requires_verification_digit(data):
    identification_type = user_identification_type_from_matias(data)
    return identification_type in (User.IDENTIFICATION_NIT, User.IDENTIFICATION_CC)


def remote_records(data):
    records = get_records(data)
    if records:
        return records
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("customers"), list):
        return data["customers"]
    if isinstance(data, dict) and isinstance(data.get("dataRecords"), dict) and isinstance(data["dataRecords"].get("data"), list):
        return data["dataRecords"]["data"]
    return []


def extract_remote_company(raw, *, default_enabled=False):
    if not isinstance(raw, dict):
        return {"id": "", "client_uuid": "", "name": "", "nit": "", "email": "", "enabled": False, "status": "", "subscription": {}, "raw": {}}
    records = remote_records(raw)
    single_data_record = raw.get("dataRecords") if isinstance(raw.get("dataRecords"), dict) and not isinstance(raw["dataRecords"].get("data"), list) else None
    data = records[0] if records else single_data_record or (raw.get("data") if isinstance(raw.get("data"), dict) else raw)
    relation = data.get("company") if isinstance(data.get("company"), dict) else {}
    raw_enabled = relation.get("active", data.get("enabled", data.get("active", data.get("is_active"))))
    deleted_at = relation.get("deleted_at") or data.get("deleted_at")
    enabled = False if deleted_at else (
        default_enabled if raw_enabled is None else raw_enabled in (True, 1, "1", "true", "TRUE", "active", "ACTIVE", "enabled", "ENABLED")
    )
    return {
        "id": str(data.get("id") or data.get("company_id") or data.get("matias_company_id") or data.get("external_id") or ""),
        "client_uuid": str(data.get("client_uuid") or data.get("uuid") or data.get("company_uuid") or data.get("customer_uuid") or ""),
        "name": data.get("company_name") or data.get("name") or data.get("business_name") or data.get("legal_name") or "",
        "nit": normalize_nit(data.get("dni") or data.get("nit") or data.get("identification_number") or ""),
        "email": normalize_email(data.get("email") or ""),
        "enabled": enabled,
        "status": str(data.get("status") or data.get("state") or ""),
        "subscription": data.get("subscription") if isinstance(data.get("subscription"), dict) else {},
        "raw": sanitized_payload(data),
    }


def _normalize_matias_create_mobile(value):
    raw_mobile = str(value or "").strip()
    mobile_digits = "".join(ch for ch in raw_mobile if ch.isdigit())
    if mobile_digits.startswith("57") and len(mobile_digits) == 12:
        mobile_digits = mobile_digits[2:]
    return mobile_digits if 7 <= len(mobile_digits) <= 15 else raw_mobile


def _generate_matias_customer_password(length=16):
    import secrets
    import string

    alphabet = string.ascii_letters + string.digits + "!@#$%^&*"
    chars = [
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.digits),
        secrets.choice("!@#$%^&*"),
        *[secrets.choice(alphabet) for _ in range(max(length, 12) - 4)],
    ]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def _build_customer_create_payload(company, *, password, password_confirmation=None, data=None):
    data = data or {}
    payload = {
        "first_name": str(data.get("first_name", company.owner_first_name) or company.legal_name).strip()[:100],
        "last_name": str(data.get("last_name", company.owner_last_name) or "").strip()[:100],
        "company_name": str(data.get("company_name", company.legal_name)).strip(),
        "email": normalize_email(data.get("email", company.email)),
        "password": password,
        "password_confirmation": password_confirmation if password_confirmation is not None else password,
        "dni": company.nit,
        "country_id": int(data.get("country_id") or company.country_id),
        "city_id": int(data.get("city_id") or company.city_id),
        "identity_document_id": int(data.get("identity_document_id") or company.identity_document_id),
        "type_organization_id": int(data.get("organization_type_id") or company.organization_type_id),
        "tax_regime_id": int(data.get("accounting_regime_id") or company.accounting_regime_id),
        "tax_level_id": int(data.get("fiscal_regime_id") or company.fiscal_regime_id),
        "address": str(data.get("address", company.address) or "").strip(),
        "mobile": _normalize_matias_create_mobile(data.get("mobile", company.mobile)),
    }
    trade_name = str(data.get("trade_name", company.trade_name) or "").strip()
    if trade_name:
        payload["trade_name"] = trade_name
    phone = str(data.get("phone", company.phone) or "").strip()
    if phone:
        payload["phone"] = phone
    return payload


def _build_customer_update_records(company, data):
    country_id = int(data.get("country_id") or company.country_id or 45)
    clean_mobile = _normalize_matias_create_mobile(data.get("mobile", company.mobile))
    records = {
        "country_id": country_id,
        "dni": company.nit,
        "company_name": str(data.get("company_name", company.legal_name)).strip(),
        "email": normalize_email(data.get("email", company.email)),
        "address": str(data.get("address", company.address)).strip(),
        "mobile": clean_mobile,
    }
    trade_name = str(data.get("trade_name", company.trade_name) or "").strip()
    if trade_name:
        records["trade_name"] = trade_name
    phone = str(data.get("phone", company.phone) or "").strip()
    if phone:
        records["phone"] = phone
    for payload_key, data_key, attr_key in (
        ("city_id", "city_id", "city_id"),
        ("identity_document_id", "identity_document_id", "identity_document_id"),
        ("type_organization_id", "organization_type_id", "organization_type_id"),
        ("tax_regime_id", "accounting_regime_id", "accounting_regime_id"),
        ("tax_level_id", "fiscal_regime_id", "fiscal_regime_id"),
    ):
        raw_val = data.get(data_key) or getattr(company, attr_key, "")
        if str(raw_val).isdigit():
            records[payload_key] = int(raw_val)
    return records


def is_parent_company(remote, connection):
    parent_uuid = str(connection.parent_company_uuid or "").strip()
    parent_nit = normalize_nit(connection.external_company_nit)
    return bool((parent_uuid and remote["client_uuid"] == parent_uuid) or (parent_nit and remote["nit"] == parent_nit))


def provider_status_for_remote(remote):
    # MATIAS's documented customer listing guarantees client_uuid, not a numeric id.
    if remote["client_uuid"]:
        return CompanyProviderLink.STATUS_REGISTERED if remote["enabled"] else CompanyProviderLink.STATUS_REMOTE_DISABLED
    return CompanyProviderLink.STATUS_REMOTE_CREATED_IDENTIFIERS_PENDING


class MatiasCompanyClient:
    def __init__(self, connection=None):
        self.connection = connection or get_connection()
        self.token = decrypt_secret(self.connection.encrypted_access_token)

    def _request(self, endpoint, *, method="GET", payload=None):
        return matias_request(self.connection, endpoint, method=method, token=self.token, payload=payload)

    def list_companies(self, *, page=None, is_active=1):
        endpoint = f"/company/customers?is_active={int(is_active)}"
        if page is not None:
            endpoint = f"{endpoint}&page={int(page)}"
        return self._request(endpoint)

    def create_company(self, *, parent_uuid, payload):
        return self._request(f"/company/{parent_uuid}/customer", method="POST", payload=payload)

    def get_company(self, *, client_uuid):
        return self._request(f"/company?client_uuid={client_uuid}")

    def update_company(self, *, client_uuid, payload):
        return self._request(f"/company/customers/{client_uuid}", method="PUT", payload=payload)

    def disable_company(self, *, client_uuid):
        return self._request(f"/company/customers/{client_uuid}", method="DELETE")

    def enable_company(self, *, client_uuid):
        return self._request(f"/company/customers/{client_uuid}/enable", method="POST")

    def get_company_stats(self, *, client_uuid):
        return self._request(f"/company/customers/{client_uuid}/stats")

    def get_settings(self, *, client_uuid):
        return self._request(f"/company/settings?client_uuid={client_uuid}")

    def update_setting(self, *, client_uuid, setting_id, value):
        records = json.dumps([{"id": int(setting_id), "value": str(value)}], separators=(",", ":"))
        return self._request(
            f"/company/settings?client_uuid={client_uuid}",
            method="PUT",
            payload={"records": records},
        )


class CompanyApplicationService:
    def __init__(self, *, user=None, request=None, environment=None):
        self.user = user
        self.request = request
        self.connection = get_connection(environment)
        self.client = MatiasCompanyClient(self.connection)

    def ensure_ready(self):
        if not self.connection.base_url:
            raise CompanyValidationError("La URL productiva de MATIAS no está configurada.")
        if not self.connection.enabled:
            raise CompanyValidationError("La conexión con el proveedor está desactivada.")
        if self.connection.operational_status != MatiasConnection.OP_READY:
            raise CompanyValidationError("La conexión con el proveedor aún no tiene verificados el acceso multiempresa y los catálogos necesarios.")
        if not self.connection.parent_company_uuid:
            raise CompanyValidationError("No hay un identificador principal del proveedor configurado.")
        if not self.client.token:
            raise CompanyValidationError("No hay una credencial válida configurada para el proveedor.")

    def record_attempt(self, *, company=None, operation, request_id=None, response=None, endpoint="", method="", successful=False, error_code="", error_message=""):
        values = {
            "company": company,
            "operation": operation,
            "http_method": method or (response or {}).get("method", ""),
            "endpoint": endpoint or (response or {}).get("endpoint", ""),
            "http_status": (response or {}).get("status_code") or None,
            "successful": successful,
            "error_code": error_code,
            "error_message": error_message or (response or {}).get("error", ""),
            "response_time_ms": (response or {}).get("response_time_ms"),
            "created_by": self.user if getattr(self.user, "is_authenticated", False) else None,
        }
        if request_id:
            attempt, _ = CompanySyncAttempt.objects.update_or_create(request_identifier=request_id, defaults=values)
            return attempt
        return CompanySyncAttempt.objects.create(request_identifier=None, **values)

    def find_remote_match(self, *, nit, email, strict_nit=False):
        items, response = self.list_all_remote_companies()
        if not response["ok"]:
            return None, response
        remotes = []
        for item in items:
            remote = extract_remote_company(item)
            if is_parent_company(remote, self.connection):
                continue
            remotes.append(remote)
        self.update_linked_companies_count(len(remotes))
        # Match exact NIT/document first so a reused email never hijacks a different client.
        if nit:
            for remote in remotes:
                if remote["nit"] == nit:
                    return remote, response
        if not strict_nit and email:
            for remote in remotes:
                if remote["email"] == email:
                    return remote, response
        return None, response

    def list_all_remote_companies(self):
        """Read active (is_active=1) and disabled/archived (is_active=0) pages from MATIAS."""
        items = []
        seen_uuids = set()
        response = {}

        def _append_page_items(page_items, default_enabled):
            for raw in page_items:
                if isinstance(raw, dict):
                    relation = raw.get("company") if isinstance(raw.get("company"), dict) else {}
                    has_flag = (
                        "active" in relation
                        or any(key in raw for key in ("enabled", "active", "is_active"))
                        or bool(relation.get("deleted_at") or raw.get("deleted_at"))
                    )
                    normalized = raw if has_flag else {**raw, "is_active": 1 if default_enabled else 0}
                    uuid = str(
                        normalized.get("client_uuid")
                        or normalized.get("uuid")
                        or normalized.get("company_uuid")
                        or normalized.get("customer_uuid")
                        or ""
                    ).strip()
                    if uuid:
                        if uuid in seen_uuids:
                            continue
                        seen_uuids.add(uuid)
                    items.append(normalized)
                else:
                    items.append(raw)

        for is_active in (1, 0):
            response = self.client.list_companies(is_active=is_active)
            if not response["ok"] or not response_success(response.get("data")) or not has_data_records(response.get("data")):
                return [], response

            data_records = response["data"].get("dataRecords", {})
            last_page = data_records.get("last_page", 1) if isinstance(data_records, dict) else 1
            try:
                last_page = int(last_page or 1)
            except (TypeError, ValueError):
                return [], {**response, "ok": False, "error": "El proveedor devolvió una paginación inválida."}
            if last_page < 1 or last_page > 1000:
                return [], {**response, "ok": False, "error": "El proveedor devolvió un número de páginas inválido."}

            _append_page_items(remote_records(response["data"]), bool(is_active))
            for page in range(2, last_page + 1):
                response = self.client.list_companies(page=page, is_active=is_active)
                if not response["ok"] or not response_success(response.get("data")) or not has_data_records(response.get("data")):
                    return [], response
                _append_page_items(remote_records(response["data"]), bool(is_active))
        return items, response

    def update_linked_companies_count(self, count):
        if self.connection.linked_companies_count != count:
            self.connection.linked_companies_count = count
            self.connection.save(update_fields=["linked_companies_count", "updated_at"])

    def _apply_remote_archive_state(self, company, remote):
        """Mirror MATIAS active/disabled state locally without ever hard-deleting."""
        now = timezone.now()
        if not remote["enabled"]:
            changed = []
            if company.local_status != Company.LOCAL_ARCHIVED:
                company.local_status = Company.LOCAL_ARCHIVED
                changed.append("local_status")
            if company.archived_at is None:
                company.archived_at = now
                changed.append("archived_at")
            if changed:
                changed.append("updated_at")
                company.save(update_fields=changed)
            if company.owner_user_id:
                User.objects.filter(pk=company.owner_user_id, is_active=True).update(is_active=False)
            return True
        if company.local_status == Company.LOCAL_ARCHIVED or company.archived_at is not None:
            company.local_status = Company.LOCAL_ACTIVE
            company.archived_at = None
            company.save(update_fields=["local_status", "archived_at", "updated_at"])
        return False

    def synchronize_remote_companies(self):
        """Import and reconcile active and disabled/archived MATIAS customers."""
        remote_items, response = self.list_all_remote_companies()
        self.record_attempt(operation="LIST_CUSTOMERS", response=response, method="GET", successful=response["ok"])
        if not response["ok"] or not response_success(response["data"]) or not has_data_records(response["data"]):
            raise CompanyValidationError(response.get("error") or "El proveedor no devolvió un listado válido de empresas cliente.")

        remote_companies = []
        for item in remote_items:
            remote = extract_remote_company(item)
            if not is_parent_company(remote, self.connection):
                remote_companies.append((item, remote))
        self.update_linked_companies_count(len(remote_companies))

        imported = updated = archived = skipped = 0
        now = timezone.now()
        for raw, remote in remote_companies:
            name, nit, email = remote["name"].strip(), normalize_nit(remote["nit"]), normalize_email(remote["email"])
            # A local company needs stable identity fields for safe idempotent matching.
            if not name or not nit or not email:
                skipped += 1
                continue

            is_remote_enabled = bool(remote["enabled"])
            link = CompanyProviderLink.objects.filter(
                provider=CompanyProviderLink.PROVIDER_MATIAS,
                environment=self.connection.environment,
                matias_client_uuid=remote["client_uuid"],
            ).select_related("company").first() if remote["client_uuid"] else None
            # Match non-archived first, then archived, so unique (environment, nit/email) never collide.
            company = link.company if link else (
                Company.objects.filter(environment=self.connection.environment, nit=nit, archived_at__isnull=True).first()
                or Company.objects.filter(environment=self.connection.environment, nit=nit).first()
            )
            if company is None:
                company = (
                    Company.objects.filter(environment=self.connection.environment, email=email, archived_at__isnull=True).first()
                    or Company.objects.filter(environment=self.connection.environment, email=email).first()
                )

            created = company is None
            if created:
                company = Company.objects.create(
                    environment=self.connection.environment,
                    legal_name=name,
                    nit=nit,
                    email=email,
                    owner_first_name=str(raw.get("first_name") or raw.get("owner_first_name") or "").strip(),
                    owner_last_name=str(raw.get("last_name") or raw.get("owner_last_name") or "").strip(),
                    identity_document_id=str(raw.get("identity_document_id") or ""),
                    identity_document_code=str(raw.get("identity_document_code") or ""),
                    identity_document_name=str(raw.get("identity_document_name") or ""),
                    organization_type_id=str(raw.get("type_organization_id") or raw.get("organization_type_id") or ""),
                    accounting_regime_id=str(raw.get("type_regime_id") or raw.get("accounting_regime_id") or ""),
                    fiscal_regime_id=str(raw.get("type_liability_id") or raw.get("fiscal_regime_id") or ""),
                    country_id=str(raw.get("country_id") or ""),
                    department_id=str(raw.get("department_id") or ""),
                    city_id=str(raw.get("city_id") or ""),
                    address=str(raw.get("address") or ""),
                    mobile=str(raw.get("mobile") or ""),
                    phone=str(raw.get("phone") or ""),
                    local_status=Company.LOCAL_ACTIVE if is_remote_enabled else Company.LOCAL_ARCHIVED,
                    archived_at=None if is_remote_enabled else now,
                    onboarding_status=Company.ONBOARDING_TAX_INFORMATION_PENDING,
                    created_by=self.user if getattr(self.user, "is_authenticated", False) else None,
                )
            else:
                # MATIAS is authoritative for remote identity and active/disabled state.
                company.legal_name, company.nit, company.email = name, nit, email
                company.save(update_fields=["legal_name", "nit", "email", "updated_at"])
                self._apply_remote_archive_state(company, remote)

            link, _ = CompanyProviderLink.objects.get_or_create(
                company=company,
                provider=CompanyProviderLink.PROVIDER_MATIAS,
                environment=self.connection.environment,
                defaults={"parent_company_uuid": self.connection.parent_company_uuid},
            )
            self.update_link_from_remote(link, remote)
            if not is_remote_enabled:
                archived += 1
            if created:
                imported += 1
            else:
                updated += 1

        write_audit_log(
            request=self.request,
            action="sincronizacion_clientes_proveedor",
            entity="Company",
            status=AuditLog.STATUS_SUCCESS,
            message="Sincronización de clientes activos y deshabilitados/archivados desde MATIAS.",
            metadata={
                "environment": self.connection.environment,
                "remote_count": len(remote_companies),
                "imported": imported,
                "updated": updated,
                "archived": archived,
                "skipped": skipped,
            },
        )
        return {
            "remote_count": len(remote_companies),
            "imported": imported,
            "updated": updated,
            "archived": archived,
            "skipped": skipped,
        }

    def update_link_from_remote(self, link, remote, *, status=None):
        status = status or provider_status_for_remote(remote)
        link.parent_company_uuid = self.connection.parent_company_uuid
        link.matias_company_id = remote["id"] or link.matias_company_id
        link.matias_client_uuid = remote["client_uuid"] or link.matias_client_uuid
        link.remote_name = remote["name"] or link.remote_name
        link.remote_nit = remote["nit"] or link.remote_nit
        link.remote_email = remote["email"] or link.remote_email
        link.provider_status = status
        link.enabled_in_provider = remote["enabled"]
        link.last_sync_at = timezone.now()
        link.last_success_at = timezone.now()
        link.last_error_code = ""
        link.last_error_message = ""
        link.last_remote_snapshot = remote["raw"]
        link.save()
        return link

    @transaction.atomic
    def create_local_company(self, *, data, request_id):
        existing_request = CompanySyncAttempt.objects.filter(request_identifier=request_id, operation="CREATE", company__isnull=False).first()
        if existing_request:
            return existing_request.company, existing_request.company.provider_links.filter(provider=CompanyProviderLink.PROVIDER_MATIAS, environment=self.connection.environment).first(), True

        nit = normalize_nit(data["nit"])
        email = normalize_email(data["email"])
        if nit and Company.objects.filter(
            environment=self.connection.environment,
            nit=nit,
            is_platform_issuer=True,
            archived_at__isnull=True,
        ).exists():
            raise CompanyValidationError(
                "No puedes registrar el NIT titular de la Casa de Software como cliente/subcuenta de sí misma. "
                "Este emisor factura desde la cuenta principal en /admin/facturacion sin client_uuid."
            )
        if Company.objects.filter(environment=self.connection.environment, nit=nit, archived_at__isnull=True).exists():
            raise CompanyValidationError("Ya existe una empresa activa con este NIT.")
        if Company.objects.filter(environment=self.connection.environment, email=email, archived_at__isnull=True).exists():
            raise CompanyValidationError("Ya existe una empresa activa con este correo.")

        archived_company = (
            Company.objects.filter(environment=self.connection.environment, archived_at__isnull=False)
            .filter(Q(nit=nit) | Q(email__iexact=email))
            .select_related("owner_user", "tenant")
            .first()
        )
        archived_owner_id = archived_company.owner_user_id if archived_company else None
        user_conflict = User.objects.filter(email__iexact=email)
        if archived_owner_id:
            user_conflict = user_conflict.exclude(pk=archived_owner_id)
        if user_conflict.exists():
            raise CompanyValidationError("Ya existe un usuario activo con este correo.")

        if archived_company:
            owner_user = archived_company.owner_user
            if owner_user is None:
                owner_user = User(email=email, username=unique_company_username(email))
            owner_user.email = email
            owner_user.full_name = f"{str(data['first_name']).strip()} {str(data['last_name']).strip()}".strip()
            owner_user.first_name = str(data["first_name"]).strip()
            owner_user.last_name = str(data["last_name"]).strip()
            owner_user.admin_role = User.ROLE_COMPANY
            owner_user.identification_type = user_identification_type_from_matias(data)
            owner_user.identification_number = nit
            owner_user.country = "Colombia"
            owner_user.department = str(data.get("department_id") or "")
            owner_user.city = str(data.get("city_id") or "")
            owner_user.address = str(data["address"]).strip()
            owner_user.phone_country_code = "+57"
            owner_user.phone_number = str(data["mobile"]).replace("+57", "")[-10:]
            owner_user.is_active = True
            owner_user.set_password(data["password"])
            owner_user.save()

            company = archived_company
            if data.get("tenant_id"):
                company.tenant = Tenant.objects.get(pk=data["tenant_id"])
            elif company.tenant is None:
                company.tenant = Tenant.objects.create(
                    name=str(data["company_name"]).strip(), legal_name=str(data["company_name"]).strip(),
                    nit=nit, email=email, status=Tenant.Status.ACTIVE,
                )
            company.legal_name = str(data["company_name"]).strip()
            company.trade_name = str(data.get("trade_name") or "").strip()
            company.nit = nit
            company.email = email
            company.owner_first_name = str(data["first_name"]).strip()
            company.owner_last_name = str(data["last_name"]).strip()
            company.owner_user = owner_user
            company.identity_document_id = str(data.get("identity_document_id") or "")
            company.identity_document_code = str(data.get("identity_document_code") or "")
            company.identity_document_name = str(data.get("identity_document_name") or "")
            company.verification_digit = calculate_nit_verification_digit(nit) if requires_verification_digit(data) else ""
            company.organization_type_id = str(data.get("organization_type_id") or "")
            company.organization_type_code = str(data.get("organization_type_code") or "")
            company.organization_type_name = str(data.get("organization_type_name") or "")
            company.accounting_regime_id = str(data.get("accounting_regime_id") or "")
            company.accounting_regime_code = str(data.get("accounting_regime_code") or "")
            company.accounting_regime_name = str(data.get("accounting_regime_name") or "")
            company.fiscal_regime_id = str(data.get("fiscal_regime_id") or "")
            company.fiscal_regime_code = str(data.get("fiscal_regime_code") or "")
            company.fiscal_regime_name = str(data.get("fiscal_regime_name") or "")
            company.country_id = str(data["country_id"])
            company.department_id = str(data.get("department_id") or "")
            company.city_id = str(data["city_id"])
            company.address = str(data["address"]).strip()
            company.mobile = str(data["mobile"]).strip()
            company.phone = str(data.get("phone") or "").strip()
            company.local_status = Company.LOCAL_ACTIVE
            company.archived_at = None
            company.onboarding_status = Company.ONBOARDING_COMPANY_REGISTERED
            company.save()

            TenantUser.objects.update_or_create(
                tenant=company.tenant, user=owner_user,
                defaults={"role": TenantUser.Role.OWNER, "is_active": True},
            )
            link, _ = CompanyProviderLink.objects.get_or_create(
                company=company,
                provider=CompanyProviderLink.PROVIDER_MATIAS,
                environment=self.connection.environment,
                defaults={"parent_company_uuid": self.connection.parent_company_uuid, "provider_status": CompanyProviderLink.STATUS_PENDING_CREATION},
            )
            write_audit_log(
                request=self.request,
                action="empresa_restaurada",
                entity="Company",
                entity_id=company.id,
                status=AuditLog.STATUS_SUCCESS,
                message="Cliente restaurado localmente con los nuevos datos.",
                metadata={"environment": self.connection.environment, "nit": company.nit, "email": company.email, "owner_user_id": owner_user.id},
            )
            return company, link, False
        owner_user = User(
            email=email,
            username=unique_company_username(email),
            full_name=f"{str(data['first_name']).strip()} {str(data['last_name']).strip()}".strip(),
            first_name=str(data["first_name"]).strip(),
            last_name=str(data["last_name"]).strip(),
            admin_role=User.ROLE_COMPANY,
            identification_type=user_identification_type_from_matias(data),
            identification_number=nit,
            country="Colombia",
            department=str(data.get("department_id") or ""),
            city=str(data.get("city_id") or ""),
            address=str(data["address"]).strip(),
            phone_country_code="+57",
            phone_number=str(data["mobile"]).replace("+57", "")[-10:],
            is_staff=False,
            is_superuser=False,
            is_active=True,
        )
        owner_user.set_password(data["password"])
        owner_user.save()
        company = Company.objects.create(
            tenant=Tenant.objects.get(pk=data["tenant_id"]) if data.get("tenant_id") else Tenant.objects.create(
                name=str(data["company_name"]).strip(), legal_name=str(data["company_name"]).strip(),
                nit=nit, email=email, status=Tenant.Status.ACTIVE,
            ),
            legal_name=str(data["company_name"]).strip(),
            trade_name=str(data.get("trade_name") or "").strip(),
            environment=self.connection.environment,
            nit=nit,
            email=email,
            owner_first_name=str(data["first_name"]).strip(),
            owner_last_name=str(data["last_name"]).strip(),
            owner_user=owner_user,
            identity_document_id=str(data.get("identity_document_id") or ""),
            identity_document_code=str(data.get("identity_document_code") or ""),
            identity_document_name=str(data.get("identity_document_name") or ""),
            verification_digit=calculate_nit_verification_digit(nit) if requires_verification_digit(data) else "",
            organization_type_id=str(data.get("organization_type_id") or ""),
            organization_type_code=str(data.get("organization_type_code") or ""),
            organization_type_name=str(data.get("organization_type_name") or ""),
            accounting_regime_id=str(data.get("accounting_regime_id") or ""),
            accounting_regime_code=str(data.get("accounting_regime_code") or ""),
            accounting_regime_name=str(data.get("accounting_regime_name") or ""),
            fiscal_regime_id=str(data.get("fiscal_regime_id") or ""),
            fiscal_regime_code=str(data.get("fiscal_regime_code") or ""),
            fiscal_regime_name=str(data.get("fiscal_regime_name") or ""),
            country_id=str(data["country_id"]),
            department_id=str(data.get("department_id") or ""),
            city_id=str(data["city_id"]),
            address=str(data["address"]).strip(),
            mobile=str(data["mobile"]).strip(),
            phone=str(data.get("phone") or "").strip(),
            local_status=Company.LOCAL_ACTIVE,
            onboarding_status=Company.ONBOARDING_COMPANY_REGISTERED,
            created_by=self.user if getattr(self.user, "is_authenticated", False) else None,
        )
        TenantUser.objects.update_or_create(
            tenant=company.tenant, user=owner_user,
            defaults={"role": TenantUser.Role.OWNER, "is_active": True},
        )
        link = CompanyProviderLink.objects.create(company=company, provider=CompanyProviderLink.PROVIDER_MATIAS, environment=self.connection.environment, parent_company_uuid=self.connection.parent_company_uuid, provider_status=CompanyProviderLink.STATUS_PENDING_CREATION)
        write_audit_log(
            request=self.request,
            action="empresa_creada",
            entity="Company",
            entity_id=company.id,
            status=AuditLog.STATUS_SUCCESS,
            message="Empresa creada localmente con usuario Empresa.",
            metadata={"environment": self.connection.environment, "nit": company.nit, "email": company.email, "owner_user_id": owner_user.id},
        )
        return company, link, False

    def create_company(self, *, data, request_id):
        self.ensure_ready()
        nit = normalize_nit(data["nit"])
        email = normalize_email(data["email"])
        if nit and Company.objects.filter(
            environment=self.connection.environment,
            nit=nit,
            is_platform_issuer=True,
            archived_at__isnull=True,
        ).exists():
            raise CompanyValidationError(
                "No puedes registrar el NIT titular de la Casa de Software como cliente/subcuenta de sí misma. "
                "Este emisor factura desde la cuenta principal en /admin/facturacion sin client_uuid."
            )
        previous_attempt = CompanySyncAttempt.objects.filter(
            request_identifier=request_id, operation="CREATE", company__isnull=False
        ).select_related("company").first()
        if previous_attempt and (
            previous_attempt.company.environment != self.connection.environment
            or previous_attempt.company.nit != nit
            or normalize_email(previous_attempt.company.email) != email
        ):
            raise CompanyValidationError("El identificador de solicitud ya fue usado con otros datos.")

        remote, list_response = self.find_remote_match(nit=nit, email=email)
        if not list_response["ok"]:
            raise CompanyValidationError(list_response.get("error") or "No fue posible verificar empresas existentes en el proveedor antes de crear.")
        if previous_attempt:
            company = previous_attempt.company
            link = company.provider_links.filter(
                provider=CompanyProviderLink.PROVIDER_MATIAS,
                environment=self.connection.environment,
            ).first()
            if previous_attempt.http_status == 422:
                raise CompanyValidationError(previous_attempt.error_message or "MATIAS rechazó la solicitud por datos inválidos.")
            if remote and link:
                self.update_link_from_remote(link, remote)
                self.record_attempt(company=company, operation="CREATE", request_id=request_id, response=list_response, successful=True)
            elif link and link.provider_status != CompanyProviderLink.STATUS_REGISTERED:
                # The first POST may have reached MATIAS even if its response was lost.
                # Never issue it a second time under the same idempotency key.
                link.provider_status = CompanyProviderLink.STATUS_PENDING_CREATION
                link.last_error_code = "REMOTE_CREATION_UNCONFIRMED"
                link.last_error_message = "No se confirmó el alta remota. Usa sincronizar para reconciliar antes de iniciar otra solicitud."
                link.save(update_fields=["provider_status", "last_error_code", "last_error_message", "updated_at"])
            return company

        archived_company = (
            Company.objects.filter(environment=self.connection.environment, archived_at__isnull=False)
            .filter(Q(nit=nit) | Q(email__iexact=email))
            .select_related("owner_user", "tenant")
            .first()
        )
        if not data.get("confirm_restore") and (archived_company or remote):
            existing_name = (remote or {}).get("name") or (archived_company.legal_name if archived_company else "")
            raise CompanyRestoreConfirmationRequired(
                existing_name=existing_name,
                existing_email=(remote or {}).get("email") or (archived_company.email if archived_company else email),
                existing_nit=(remote or {}).get("nit") or (archived_company.nit if archived_company else nit),
                in_matias=bool(remote),
                matias_disabled=bool(remote and not remote.get("enabled")),
                in_nuvvi_archived=bool(archived_company),
            )

        company, link, reused = self.create_local_company(data=data, request_id=request_id)
        if reused and link and link.matias_client_uuid and link.provider_status == CompanyProviderLink.STATUS_REGISTERED:
            return company
        if remote:
            if remote.get("client_uuid") and not remote.get("enabled"):
                enable_res = self.client.enable_company(client_uuid=remote["client_uuid"])
                enable_ok = enable_res["ok"] and response_success(enable_res.get("data"))
                self.record_attempt(company=company, operation="ENABLE", response=enable_res, method="POST", successful=enable_ok)
                if not enable_ok:
                    raise CompanyValidationError(enable_res.get("error") or "No se pudo restaurar el cliente archivado en MATIAS.")
                remote["enabled"] = True
            if remote.get("client_uuid"):
                records = _build_customer_update_records(company, data)
                update_res = self.client.update_company(
                    client_uuid=remote["client_uuid"],
                    payload={"records": json.dumps(records, separators=(",", ":"))},
                )
                update_ok = update_res["ok"] and response_success(update_res.get("data"))
                self.record_attempt(company=company, operation="UPDATE", response=update_res, method="PUT", successful=update_ok)
                if update_ok:
                    detail = self.client.get_company(client_uuid=remote["client_uuid"])
                    if detail["ok"]:
                        refreshed = extract_remote_company(detail["data"], default_enabled=True)
                        if refreshed.get("client_uuid"):
                            remote = refreshed
            self.update_link_from_remote(link, remote)
            self.record_attempt(company=company, operation="CREATE", request_id=request_id, response=list_response, successful=True)
            write_audit_log(request=self.request, action="empresa_sincronizada_proveedor", entity="Company", entity_id=company.id, status=AuditLog.STATUS_SUCCESS, message="Cliente restaurado y actualizado en MATIAS.", metadata={"environment": self.connection.environment, "provider_status": link.provider_status})
            return company

        payload = _build_customer_create_payload(
            company,
            password=data["password"],
            password_confirmation=data["password_confirmation"],
            data=data,
        )
        response = self.client.create_company(parent_uuid=self.connection.parent_company_uuid, payload=payload)
        success = response["ok"] and response_success(response.get("data"))
        self.record_attempt(company=company, operation="CREATE", request_id=request_id, response=response, method="POST", successful=success, error_code=str(response.get("status_code") or ""))
        remote = extract_remote_company(response.get("data"), default_enabled=True) if success else None
        if not remote or not remote.get("client_uuid"):
            remote = self.recover_remote_company(nit=nit, email=email)
        if remote:
            self.update_link_from_remote(link, remote)
            if link.matias_client_uuid:
                detail = self.client.get_company(client_uuid=link.matias_client_uuid)
                self.record_attempt(company=company, operation="VERIFY", response=detail, method="GET", successful=detail["ok"])
            write_audit_log(request=self.request, action="empresa_sincronizada_proveedor", entity="Company", entity_id=company.id, status=AuditLog.STATUS_SUCCESS, message="Empresa creada y sincronizada con el proveedor.", metadata={"environment": self.connection.environment, "provider_status": link.provider_status})
            return company
        if not success and response.get("error_type") != "TIMEOUT" and response.get("status_code") not in (500, 502, 503, 504):
            link.provider_status = CompanyProviderLink.STATUS_SYNC_ERROR
            link.last_error_code = str(response.get("status_code") or "PROVIDER_ERROR")
            link.last_error_message = response.get("error") or "El proveedor rechazó la creación."
            link.save()
            raise CompanyValidationError(link.last_error_message)

        if not remote:
            link.provider_status = CompanyProviderLink.STATUS_REMOTE_CREATED_IDENTIFIERS_PENDING if success else CompanyProviderLink.STATUS_PENDING_CREATION
            link.last_sync_at = timezone.now()
            link.last_error_code = "REMOTE_NOT_FOUND_AFTER_CREATE" if success else "REMOTE_CREATION_UNCONFIRMED"
            link.last_error_message = (
                "El proveedor aceptó la creación, pero aún no devolvió sus identificadores. Usa sincronizar para reconciliar."
                if success else
                "No se pudo confirmar el resultado del alta. Usa sincronizar para reconciliar antes de iniciar otra solicitud."
            )
            link.save()
            return company
        return company

    def ensure_remote_company(self, company, *, password=None, request_id=None):
        """Idempotently link, reactivate, update, or create an existing local Company in MATIAS.

        Never invents MATIAS/DIAN catalog IDs and never creates a duplicate if a matching
        remote company already exists by NIT or email.
        """
        self.ensure_ready()
        link, _ = CompanyProviderLink.objects.get_or_create(
            company=company,
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            environment=self.connection.environment,
            defaults={
                "parent_company_uuid": self.connection.parent_company_uuid,
                "provider_status": CompanyProviderLink.STATUS_PENDING_CREATION,
            },
        )
        if not link.parent_company_uuid and self.connection.parent_company_uuid:
            link.parent_company_uuid = self.connection.parent_company_uuid
            link.save(update_fields=["parent_company_uuid", "updated_at"])

        remote = None
        list_response = {"ok": True, "status_code": 200, "data": {}}
        if link.matias_client_uuid:
            detail = self.client.get_company(client_uuid=link.matias_client_uuid)
            if detail.get("ok") and response_success(detail.get("data")):
                candidate = extract_remote_company(detail.get("data"), default_enabled=link.enabled_in_provider)
                candidate_nit = normalize_nit(candidate.get("nit") or "")
                company_nit = normalize_nit(company.nit or "")
                if candidate.get("client_uuid") and (not company_nit or not candidate_nit or candidate_nit == company_nit):
                    remote = candidate
                    list_response = detail
                elif candidate.get("client_uuid") and company_nit and candidate_nit and candidate_nit != company_nit:
                    # Link points to a DIFFERENT document in MATIAS: fail closed, never hijack it!
                    msg = (
                        f"El vínculo MATIAS {link.matias_client_uuid} pertenece al documento {candidate_nit}, "
                        f"no a {company_nit}."
                    )
                    link.provider_status = CompanyProviderLink.STATUS_SYNC_ERROR
                    link.last_error_code = "REMOTE_NIT_MISMATCH"
                    link.last_error_message = msg
                    link.save(update_fields=["provider_status", "last_error_code", "last_error_message", "updated_at"])
                    return {"company": company, "link": link, "action": "remote_nit_mismatch", "ok": False, "error": msg}

        if remote is None:
            remote, list_response = self.find_remote_match(
                nit=company.nit,
                email=company.email,
                strict_nit=bool(company.nit),
            )
            self.record_attempt(
                company=company,
                operation="SYNC",
                response=list_response,
                method="GET",
                successful=bool(remote),
            )

        if remote and remote.get("client_uuid"):
            was_disabled = not remote.get("enabled")
            if was_disabled:
                enable_res = self.client.enable_company(client_uuid=remote["client_uuid"])
                enable_ok = bool(enable_res.get("ok") and response_success(enable_res.get("data")))
                self.record_attempt(
                    company=company,
                    operation="ENABLE",
                    response=enable_res,
                    method="POST",
                    successful=enable_ok,
                )
                if not enable_ok:
                    link.last_error_code = str(enable_res.get("status_code") or "ENABLE_ERROR")
                    link.last_error_message = enable_res.get("error") or "No se pudo habilitar el cliente en MATIAS."
                    link.save(update_fields=["last_error_code", "last_error_message", "updated_at"])
                    return {"company": company, "link": link, "action": "enable_failed", "ok": False, "error": link.last_error_message}
                remote["enabled"] = True

            records = _build_customer_update_records(company, {})
            snapshot = remote.get("raw") if isinstance(remote.get("raw"), dict) else {}
            if not snapshot and isinstance(link.last_remote_snapshot, dict):
                snapshot = link.last_remote_snapshot
            remote_mismatch = any(
                str(snapshot.get(k) or "") != str(records.get(k) or "")
                for k in (
                    "identity_document_id",
                    "type_organization_id",
                    "tax_regime_id",
                    "tax_level_id",
                    "company_name",
                    "email",
                    "address",
                    "city_id",
                )
                if k in records and records.get(k) not in (None, "")
            )
            update_ok = True
            update_error = ""
            if was_disabled or remote_mismatch:
                update_res = self.client.update_company(
                    client_uuid=remote["client_uuid"],
                    payload={"records": json.dumps(records, separators=(",", ":"))},
                )
                update_ok = bool(update_res.get("ok") and response_success(update_res.get("data")))
                update_error = "" if update_ok else str(update_res.get("error") or "MATIAS rechazó la actualización del cliente.")
                self.record_attempt(
                    company=company,
                    operation="UPDATE",
                    response=update_res,
                    method="PUT",
                    successful=update_ok,
                )
                if update_ok:
                    detail = self.client.get_company(client_uuid=remote["client_uuid"])
                    if detail.get("ok"):
                        refreshed = extract_remote_company(detail.get("data"), default_enabled=True)
                        if refreshed.get("client_uuid"):
                            remote = refreshed

            self.update_link_from_remote(link, remote)
            return {
                "company": company,
                "link": link,
                "action": "reactivated" if was_disabled else ("updated" if (remote_mismatch and update_ok) else "linked_existing"),
                "ok": bool(link.matias_client_uuid and link.enabled_in_provider),
                "update_ok": update_ok,
                "error": update_error,
            }

        if not list_response.get("ok"):
            link.provider_status = CompanyProviderLink.STATUS_SYNC_ERROR
            link.last_sync_at = timezone.now()
            link.last_error_code = str(list_response.get("status_code") or "SYNC_ERROR")
            link.last_error_message = list_response.get("error") or "No se pudo consultar el proveedor antes de crear el cliente."
            link.save()
            return {
                "company": company,
                "link": link,
                "action": "lookup_failed",
                "ok": False,
                "error": link.last_error_message,
            }

        required_catalog_attrs = (
            ("country_id", company.country_id),
            ("city_id", company.city_id),
            ("identity_document_id", company.identity_document_id),
            ("organization_type_id", company.organization_type_id),
            ("accounting_regime_id", company.accounting_regime_id),
            ("fiscal_regime_id", company.fiscal_regime_id),
        )
        missing = [name for name, val in required_catalog_attrs if not str(val or "").strip().isdigit()]
        if missing:
            msg = f"Faltan IDs de catálogos MATIAS para dar de alta el cliente: {', '.join(missing)}."
            link.provider_status = CompanyProviderLink.STATUS_SYNC_ERROR
            link.last_sync_at = timezone.now()
            link.last_error_code = "MISSING_CATALOG_IDS"
            link.last_error_message = msg
            link.save()
            return {
                "company": company,
                "link": link,
                "action": "missing_catalog_ids",
                "ok": False,
                "missing": missing,
                "error": msg,
            }

        customer_password = password if (password and len(str(password)) >= 8) else _generate_matias_customer_password()
        payload = _build_customer_create_payload(
            company,
            password=customer_password,
            password_confirmation=customer_password,
        )
        response = self.client.create_company(parent_uuid=self.connection.parent_company_uuid, payload=payload)
        success = bool(response.get("ok") and response_success(response.get("data")))
        self.record_attempt(
            company=company,
            operation="CREATE",
            request_id=request_id,
            response=response,
            method="POST",
            successful=success,
            error_code=str(response.get("status_code") or ""),
        )
        created_remote = extract_remote_company(response.get("data"), default_enabled=True) if success else None
        if not created_remote or not created_remote.get("client_uuid"):
            created_remote = self.recover_remote_company(
                nit=company.nit,
                email=company.email,
                strict_nit=bool(company.nit),
            )
        if created_remote and created_remote.get("client_uuid"):
            self.update_link_from_remote(link, created_remote)
            detail = self.client.get_company(client_uuid=link.matias_client_uuid)
            self.record_attempt(
                company=company,
                operation="VERIFY",
                response=detail,
                method="GET",
                successful=bool(detail.get("ok")),
            )
            write_audit_log(
                request=self.request,
                action="empresa_sincronizada_proveedor",
                entity="Company",
                entity_id=company.id,
                status=AuditLog.STATUS_SUCCESS,
                message="Empresa creada y verificada en MATIAS desde provisión automática.",
                metadata={
                    "environment": self.connection.environment,
                    "provider_status": link.provider_status,
                    "client_uuid": link.matias_client_uuid,
                },
            )
            return {
                "company": company,
                "link": link,
                "action": "created",
                "ok": True,
                "error": "",
            }

        if not success and response.get("error_type") != "TIMEOUT" and response.get("status_code") not in (500, 502, 503, 504):
            link.provider_status = CompanyProviderLink.STATUS_SYNC_ERROR
            link.last_sync_at = timezone.now()
            link.last_error_code = str(response.get("status_code") or "PROVIDER_ERROR")
            link.last_error_message = response.get("error") or "El proveedor rechazó la creación."
            link.save()
            return {
                "company": company,
                "link": link,
                "action": "create_rejected",
                "ok": False,
                "error": link.last_error_message,
            }

        link.provider_status = (
            CompanyProviderLink.STATUS_REMOTE_CREATED_IDENTIFIERS_PENDING
            if success
            else CompanyProviderLink.STATUS_PENDING_CREATION
        )
        link.last_sync_at = timezone.now()
        link.last_error_code = "REMOTE_NOT_FOUND_AFTER_CREATE" if success else "REMOTE_CREATION_UNCONFIRMED"
        link.last_error_message = (
            "El proveedor aceptó la creación, pero aún no devolvió sus identificadores. Usa sincronizar para reconciliar."
            if success
            else "No se pudo confirmar el resultado del alta. Usa sincronizar para reconciliar antes de iniciar otra solicitud."
        )
        link.save()
        return {
            "company": company,
            "link": link,
            "action": "create_unconfirmed",
            "ok": False,
            "error": link.last_error_message,
        }

    def release_archived_matias_customer_email(self, *, nit, new_email):
        """SANDBOX-ONLY explicit helper to free a reused email held by an archived customer.

        Preserves the archived customer's document (NIT/CC), client_uuid, consumptions, and history.
        Temporarily enables the relationship (required by MATIAS PUT), updates the email,
        verifies the updated email via GET, and disables the relationship again.
        NEVER allowed in production and NEVER invoked automatically by checkout.
        """
        self.ensure_ready()
        if self.connection.environment != MatiasConnection.ENVIRONMENT_SANDBOX:
            raise CompanyValidationError(
                "Esta utilidad de liberación de correo archivado solo está permitida en ambiente Sandbox."
            )
        clean_nit = normalize_nit(nit)
        clean_new_email = normalize_email(new_email)
        if not clean_nit or not clean_new_email:
            raise CompanyValidationError("Debes indicar NIT/documento y el nuevo correo alias.")

        remote, list_res = self.find_remote_match(nit=clean_nit, email="", strict_nit=True)
        if not list_res.get("ok"):
            raise CompanyValidationError(list_res.get("error") or "No se pudo consultar el listado de clientes en MATIAS.")
        if not remote or not remote.get("client_uuid"):
            raise CompanyValidationError(f"No se encontró cliente remoto en MATIAS Sandbox con documento {clean_nit}.")

        client_uuid = remote["client_uuid"]
        old_email = remote.get("email") or ""
        was_disabled = not remote.get("enabled")
        local_company = Company.objects.filter(environment=self.connection.environment, nit=clean_nit).first()

        if was_disabled:
            enable_res = self.client.enable_company(client_uuid=client_uuid)
            enable_ok = bool(enable_res.get("ok") and response_success(enable_res.get("data")))
            if local_company:
                self.record_attempt(company=local_company, operation="ENABLE", response=enable_res, method="POST", successful=enable_ok)
            if not enable_ok:
                raise CompanyValidationError(enable_res.get("error") or "MATIAS no permitió habilitar temporalmente la ficha archivada.")

        update_ok = False
        update_error = ""
        verified_email = ""
        try:
            if local_company:
                records = _build_customer_update_records(local_company, {"email": clean_new_email})
            else:
                raw = remote.get("raw") if isinstance(remote.get("raw"), dict) else {}
                records = {
                    "country_id": int(raw.get("country_id") or 45),
                    "dni": clean_nit,
                    "company_name": str(remote.get("name") or clean_nit).strip(),
                    "email": clean_new_email,
                    "address": str(raw.get("address") or "Sin dirección").strip(),
                    "mobile": _normalize_matias_create_mobile(raw.get("mobile") or "3000000000"),
                }
            records["email"] = clean_new_email
            update_res = self.client.update_company(
                client_uuid=client_uuid,
                payload={"records": json.dumps(records, separators=(",", ":"))},
            )
            update_ok = bool(update_res.get("ok") and response_success(update_res.get("data")))
            update_error = "" if update_ok else str(update_res.get("error") or "MATIAS rechazó la actualización del correo.")
            if local_company:
                self.record_attempt(company=local_company, operation="UPDATE", response=update_res, method="PUT", successful=update_ok)

            detail = self.client.get_company(client_uuid=client_uuid)
            if detail.get("ok") and response_success(detail.get("data")):
                refreshed = extract_remote_company(detail.get("data"), default_enabled=True)
                verified_email = normalize_email(refreshed.get("email") or "")
        finally:
            if was_disabled:
                disable_res = self.client.disable_company(client_uuid=client_uuid)
                disable_ok = bool(disable_res.get("ok") and response_success(disable_res.get("data")))
                if local_company:
                    self.record_attempt(company=local_company, operation="DISABLE", response=disable_res, method="DELETE", successful=disable_ok)

        # Also check whether the OLD email still appears anywhere in MATIAS customer list
        still_present_match, _ = self.find_remote_match(nit="", email=old_email, strict_nit=False) if old_email else (None, {})
        old_email_freed_in_listing = not bool(still_present_match and still_present_match.get("client_uuid") == client_uuid)

        if local_company and update_ok and verified_email == clean_new_email:
            local_company.email = clean_new_email
            local_company.save(update_fields=["email", "updated_at"])
            link = local_company.provider_links.filter(
                provider=CompanyProviderLink.PROVIDER_MATIAS,
                environment=self.connection.environment,
            ).first()
            if link:
                link.remote_email = clean_new_email
                link.enabled_in_provider = not was_disabled
                link.provider_status = CompanyProviderLink.STATUS_REMOTE_DISABLED if was_disabled else CompanyProviderLink.STATUS_REGISTERED
                link.last_sync_at = timezone.now()
                link.save(update_fields=["remote_email", "enabled_in_provider", "provider_status", "last_sync_at", "updated_at"])

        write_audit_log(
            request=self.request,
            action="sandbox_archived_matias_email_released",
            entity="companies.Company",
            entity_id=local_company.id if local_company else None,
            status=AuditLog.STATUS_SUCCESS if (update_ok and verified_email == clean_new_email) else AuditLog.STATUS_WARNING,
            message=f"Liberación explícita de correo archivado en MATIAS Sandbox ({clean_nit}).",
            error_message=update_error[:300],
            metadata={
                "nit": clean_nit,
                "client_uuid": client_uuid,
                "old_email": old_email,
                "new_email": clean_new_email,
                "verified_email": verified_email,
                "old_email_freed_in_listing": old_email_freed_in_listing,
                "was_disabled": was_disabled,
            },
        )
        return {
            "ok": bool(update_ok and verified_email == clean_new_email),
            "client_uuid": client_uuid,
            "nit": clean_nit,
            "old_email": old_email,
            "new_email": clean_new_email,
            "verified_email": verified_email,
            "old_email_freed_in_listing": old_email_freed_in_listing,
            "error": update_error,
        }

    def recover_remote_company(self, *, nit, email, strict_nit=False):
        for delay in (0, 0.5, 1):
            if delay:
                time.sleep(delay)
            remote, _ = self.find_remote_match(nit=nit, email=email, strict_nit=strict_nit)
            if remote:
                return remote
        return None

    def sync_company(self, company):
        self.ensure_ready()
        link, _ = CompanyProviderLink.objects.get_or_create(company=company, provider=CompanyProviderLink.PROVIDER_MATIAS, environment=self.connection.environment)
        remote, response = self.find_remote_match(nit=company.nit, email=company.email)
        self.record_attempt(company=company, operation="SYNC", response=response, method="GET", successful=bool(remote))
        if not remote:
            link.provider_status = CompanyProviderLink.STATUS_REMOTE_NOT_FOUND if response["ok"] else CompanyProviderLink.STATUS_SYNC_ERROR
            link.last_sync_at = timezone.now()
            link.last_error_code = str(response.get("status_code") or "REMOTE_NOT_FOUND")
            link.last_error_message = response.get("error") or "La empresa no fue encontrada en el proveedor."
            link.save()
            return company
        self.update_link_from_remote(link, remote)
        self._apply_remote_archive_state(company, remote)
        refresh_company_onboarding_status(company, link=link)
        return company

    def update_company(self, company, *, data):
        link = company.provider_links.filter(provider=CompanyProviderLink.PROVIDER_MATIAS, environment=self.connection.environment).first()
        if not link or not link.matias_company_id or not link.matias_client_uuid:
            raise CompanyValidationError("La empresa no tiene identificadores completos del proveedor para editar.")
        new_nit = normalize_nit(data.get("nit", company.nit))
        new_email = normalize_email(data.get("email", company.email))
        if new_nit != company.nit:
            raise CompanyValidationError("MATIAS no documenta la actualización del NIT del cliente; no se modificó la empresa.")
        if Company.objects.filter(environment=self.connection.environment, nit=new_nit).exclude(id=company.id).exists():
            raise CompanyValidationError("Ya existe una empresa con este NIT.")
        if Company.objects.filter(environment=self.connection.environment, email=new_email).exclude(id=company.id).exists():
            raise CompanyValidationError("Ya existe una empresa con este correo.")
        previous = {"legal_name": company.legal_name, "nit": company.nit, "email": company.email}
        payload = {
            "company_name": str(data.get("company_name", company.legal_name)).strip(),
            "email": new_email,
            "mobile": str(data.get("mobile", company.mobile)).strip(),
        }
        provider_fields_changed = (
            payload["company_name"] != company.legal_name
            or str(data.get("trade_name", company.trade_name) or "").strip() != company.trade_name
            or new_email != normalize_email(company.email)
            or payload["mobile"] != company.mobile
            or any(
                field in data and str(data.get(field) or "").strip() != str(getattr(company, field, "") or "").strip()
                for field in (
                    "phone",
                    "address",
                    "country_id",
                    "city_id",
                    "identity_document_id",
                    "organization_type_id",
                    "accounting_regime_id",
                    "fiscal_regime_id",
                )
            )
        )
        if provider_fields_changed:
            link.provider_status = CompanyProviderLink.STATUS_PENDING_UPDATE
            link.save(update_fields=["provider_status", "updated_at"])
            records = _build_customer_update_records(company, data)
            response = self.client.update_company(
                client_uuid=link.matias_client_uuid,
                payload={"records": json.dumps(records, separators=(",", ":"))},
            )
            response_ok = bool(response["ok"] and response_success(response.get("data")))
            self.record_attempt(company=company, operation="UPDATE", response=response, method="PUT", successful=response_ok)
            if not response_ok:
                link.provider_status = CompanyProviderLink.STATUS_SYNC_ERROR
                link.last_error_code = str(response.get("status_code") or "PROVIDER_ERROR")
                link.last_error_message = response.get("error") or "El proveedor rechazó la actualización."
                link.save()
                raise CompanyValidationError(link.last_error_message)
            company.legal_name = payload["company_name"]
        company.nit = new_nit
        company.email = new_email
        for field in (
            "trade_name", "owner_first_name", "owner_last_name", "identity_document_id", "identity_document_code",
            "identity_document_name", "verification_digit", "organization_type_id", "organization_type_code",
            "organization_type_name", "accounting_regime_id", "accounting_regime_code", "accounting_regime_name",
            "fiscal_regime_id", "fiscal_regime_code", "fiscal_regime_name", "department_id", "city_id",
            "country_id", "address", "mobile", "phone", "notes", "assigned_executive",
        ):
            if field in data:
                setattr(company, field, str(data.get(field) or "").strip())
        if "onboarding_status" in data:
            valid_statuses = {choice[0] for choice in Company.ONBOARDING_CHOICES}
            requested_status = str(data.get("onboarding_status") or "").strip()
            if requested_status in valid_statuses:
                company.onboarding_status = requested_status
        company.save()
        if provider_fields_changed:
            detail = self.client.get_company(client_uuid=link.matias_client_uuid)
            remote = extract_remote_company(detail["data"]) if detail["ok"] else {"id": link.matias_company_id, "client_uuid": link.matias_client_uuid, "name": company.legal_name, "nit": company.nit, "email": company.email, "enabled": link.enabled_in_provider, "raw": {}}
            self.update_link_from_remote(link, remote)

        access_fields_present = any(
            key in data
            for key in ("access_email", "access_username", "access_is_active", "access_password")
        )
        if access_fields_present:
            self._update_company_access_user(company, data)

        write_audit_log(request=self.request, tenant=company.tenant, action="empresa_actualizada_proveedor" if provider_fields_changed else "empresa_actualizada_localmente", entity="Company", entity_id=company.id, status=AuditLog.STATUS_SUCCESS, message="Empresa actualizada en NUVVI y el proveedor." if provider_fields_changed else "Información complementaria de la empresa actualizada en NUVVI.", metadata={"previous": previous, "current": payload, "provider_sync": provider_fields_changed})
        return company

    def _update_company_access_user(self, company, data):
        owner = company.owner_user
        access_email = normalize_email(data.get("access_email") or (owner.email if owner else company.email))
        access_username = (data.get("access_username") or "").strip().lower()
        access_password = data.get("access_password") or ""
        access_is_active = data.get("access_is_active")

        if not access_email:
            raise CompanyValidationError("El correo de acceso del cliente es obligatorio.")

        if owner is None:
            if User.objects.filter(email__iexact=access_email).exists():
                raise CompanyValidationError("Ya existe un usuario registrado con este correo de acceso.")
            if access_username and User.objects.filter(username__iexact=access_username).exists():
                raise CompanyValidationError("Este nombre de usuario ya está en uso.")
            if not access_password:
                raise CompanyValidationError("Ingresa una contraseña para crear el acceso del cliente.")
            full_name = f"{company.owner_first_name} {company.owner_last_name}".strip() or company.legal_name
            owner = User.objects.create_user(
                email=access_email,
                password=access_password,
                username=access_username or None,
                first_name=company.owner_first_name,
                last_name=company.owner_last_name,
                full_name=full_name,
                is_active=True if access_is_active is None else bool(access_is_active),
                is_staff=False,
            )
            company.owner_user = owner
            company.save(update_fields=["owner_user", "updated_at"])
            if company.tenant_id:
                TenantUser.objects.update_or_create(
                    tenant=company.tenant,
                    user=owner,
                    defaults={"role": TenantUser.Role.OWNER, "is_active": owner.is_active},
                )
            write_audit_log(
                request=self.request,
                tenant=company.tenant,
                action="usuario_acceso_cliente_creado",
                entity="accounts.User",
                entity_id=owner.id,
                status=AuditLog.STATUS_SUCCESS,
                message="Acceso al portal creado para el cliente.",
                metadata={"company_id": str(company.id), "email": owner.email, "username": owner.username or ""},
            )
            return

        if User.objects.filter(email__iexact=access_email).exclude(pk=owner.pk).exists():
            raise CompanyValidationError("Ya existe otro usuario con este correo de acceso.")
        if access_username and User.objects.filter(username__iexact=access_username).exclude(pk=owner.pk).exists():
            raise CompanyValidationError("Este nombre de usuario ya está en uso.")

        owner.email = access_email
        if "access_username" in data:
            owner.username = access_username or None
        owner.first_name = company.owner_first_name
        owner.last_name = company.owner_last_name
        owner.full_name = f"{company.owner_first_name} {company.owner_last_name}".strip() or company.legal_name
        if access_is_active is not None:
            owner.is_active = bool(access_is_active)
        password_changed = False
        if access_password:
            owner.set_password(access_password)
            password_changed = True
        owner.save()
        if company.tenant_id and access_is_active is not None:
            TenantUser.objects.filter(tenant=company.tenant, user=owner).update(is_active=owner.is_active)
        write_audit_log(
            request=self.request,
            tenant=company.tenant,
            action="usuario_acceso_cliente_actualizado",
            entity="accounts.User",
            entity_id=owner.id,
            status=AuditLog.STATUS_SUCCESS,
            message="Datos de acceso del cliente actualizados.",
            metadata={
                "company_id": str(company.id),
                "email": owner.email,
                "username": owner.username or "",
                "is_active": owner.is_active,
                "password_changed": password_changed,
            },
        )

    def archive_company(self, company):
        if company.tenant_id:
            from apps.subscriptions.models import Subscription

            other_active_companies = Company.objects.filter(
                tenant_id=company.tenant_id,
                archived_at__isnull=True,
            ).exclude(pk=company.pk).exists()
            if not other_active_companies:
                blocking_sub = (
                    Subscription.objects.filter(tenant_id=company.tenant_id)
                    .exclude(
                        status__in=[
                            Subscription.Status.ARCHIVED,
                            Subscription.Status.CANCELED,
                            Subscription.Status.EXPIRED,
                            Subscription.Status.INACTIVE,
                        ]
                    )
                    .order_by("-created_at")
                    .first()
                )
                if blocking_sub:
                    status_label = {
                        Subscription.Status.ACTIVE: "activa",
                        Subscription.Status.TRIALING: "en prueba",
                        Subscription.Status.PAST_DUE: "en mora",
                        Subscription.Status.PENDING: "pendiente",
                        Subscription.Status.SUSPENDED: "suspendida",
                    }.get(blocking_sub.status, blocking_sub.status)
                    raise CompanyValidationError(
                        f"No puedes desactivar y archivar este cliente porque tiene la suscripción #{blocking_sub.pk} ({status_label}). Primero desactiva y archiva la suscripción en Suscripciones y Cobros."
                    )

        link = company.provider_links.filter(provider=CompanyProviderLink.PROVIDER_MATIAS, environment=self.connection.environment).first()
        if link and not link.matias_client_uuid and link.provider_status in (
            CompanyProviderLink.STATUS_PENDING_CREATION,
            CompanyProviderLink.STATUS_REMOTE_CREATED_IDENTIFIERS_PENDING,
        ):
            self.ensure_ready()
            remote, list_response = self.find_remote_match(nit=company.nit, email=company.email)
            if not list_response["ok"]:
                raise CompanyValidationError(list_response.get("error") or "No se pudo verificar si el cliente existe en el proveedor antes de eliminar.")
            if remote:
                self.update_link_from_remote(link, remote)

        if not link or not link.matias_client_uuid:
            if link:
                link.enabled_in_provider = False
                link.last_sync_at = timezone.now()
                link.save(update_fields=["enabled_in_provider", "last_sync_at", "updated_at"])
            company.local_status = Company.LOCAL_ARCHIVED
            company.archived_at = timezone.now()
            company.save(update_fields=["local_status", "archived_at", "updated_at"])
            if company.owner_user_id:
                User.objects.filter(pk=company.owner_user_id).update(is_active=False)
            write_audit_log(
                request=self.request,
                action="empresa_eliminada",
                entity="Company",
                entity_id=company.id,
                status=AuditLog.STATUS_SUCCESS,
                message="Cliente archivado en NUVVI (no estaba registrado en el proveedor).",
                metadata={"environment": self.connection.environment, "provider_client_uuid": ""},
            )
            return company

        self.ensure_ready()
        response = self.client.disable_company(client_uuid=link.matias_client_uuid)
        successful = response["ok"] and response_success(response.get("data"))
        self.record_attempt(company=company, operation="DELETE", response=response, method="DELETE", successful=successful, error_code=str(response.get("status_code") or ""))
        if not successful:
            link.provider_status = CompanyProviderLink.STATUS_SYNC_ERROR
            link.last_error_code = str(response.get("status_code") or "PROVIDER_ERROR")
            link.last_error_message = response.get("error") or "El proveedor no confirmó la desactivación de la empresa."
            link.save(update_fields=["provider_status", "last_error_code", "last_error_message", "updated_at"])
            raise CompanyValidationError(link.last_error_message)

        link.provider_status = CompanyProviderLink.STATUS_REMOTE_DISABLED
        link.enabled_in_provider = False
        link.last_sync_at = timezone.now()
        link.last_success_at = timezone.now()
        link.last_error_code = ""
        link.last_error_message = ""
        link.last_remote_snapshot = sanitized_payload(response.get("data", {}))
        link.save()
        company.local_status = Company.LOCAL_ARCHIVED
        company.archived_at = timezone.now()
        company.save(update_fields=["local_status", "archived_at", "updated_at"])
        if company.owner_user_id:
            User.objects.filter(pk=company.owner_user_id).update(is_active=False)
        write_audit_log(request=self.request, action="empresa_eliminada", entity="Company", entity_id=company.id, status=AuditLog.STATUS_SUCCESS, message="Empresa archivada en NUVVI y deshabilitada en el proveedor.", metadata={"environment": self.connection.environment, "provider_client_uuid": link.matias_client_uuid})
        return company

    def provider_action(self, company, *, action):
        link = company.provider_links.filter(provider=CompanyProviderLink.PROVIDER_MATIAS, environment=self.connection.environment).first()
        if not link or not link.matias_client_uuid:
            raise CompanyValidationError("La empresa no tiene identificador de cliente en el proveedor para ejecutar esta acción.")
        response = self.client.enable_company(client_uuid=link.matias_client_uuid) if action == "ENABLE" else self.client.disable_company(client_uuid=link.matias_client_uuid)
        self.record_attempt(company=company, operation=action, response=response, method="POST" if action == "ENABLE" else "DELETE", successful=response["ok"])
        if not response["ok"] or not response_success(response.get("data")):
            raise CompanyValidationError(response.get("error") or "El proveedor rechazó la acción solicitada.")
        link.provider_status = CompanyProviderLink.STATUS_REGISTERED if action == "ENABLE" else CompanyProviderLink.STATUS_REMOTE_DISABLED
        link.enabled_in_provider = action == "ENABLE"
        link.last_sync_at = timezone.now()
        link.last_success_at = timezone.now()
        link.last_error_code = ""
        link.last_error_message = ""
        link.last_remote_snapshot = sanitized_payload(response.get("data", {}))
        link.save()
        if action == "ENABLE":
            refresh_company_onboarding_status(company, link=link)
        return company

    def stats(self, company):
        link = company.provider_links.filter(provider=CompanyProviderLink.PROVIDER_MATIAS, environment=self.connection.environment).first()
        if not link or not link.matias_client_uuid:
            raise CompanyValidationError("La empresa no tiene identificador en el proveedor para consultar estadísticas.")
        response = self.client.get_company_stats(client_uuid=link.matias_client_uuid)
        self.record_attempt(company=company, operation="STATS", response=response, method="GET", successful=response["ok"])
        if not response["ok"]:
            raise CompanyValidationError(response.get("error") or "No se pudieron consultar las estadísticas del proveedor.")
        return sanitized_payload(response["data"])

    def settings(self, company):
        link = company.provider_links.filter(provider=CompanyProviderLink.PROVIDER_MATIAS, environment=self.connection.environment).first()
        if not link or not link.matias_client_uuid:
            raise CompanyValidationError("La empresa no tiene identificador en el proveedor para consultar la configuración.")
        response = self.client.get_settings(client_uuid=link.matias_client_uuid)
        if not response["ok"]:
            raise CompanyValidationError(response.get("error") or "No se pudo consultar la configuración del proveedor.")
        return sanitized_payload(response["data"])

    def update_setting(self, company, *, setting_id, value):
        link = company.provider_links.filter(provider=CompanyProviderLink.PROVIDER_MATIAS, environment=self.connection.environment).first()
        if not link or not link.matias_client_uuid:
            raise CompanyValidationError("La empresa no tiene identificador en el proveedor para actualizar la configuración.")
        response = self.client.update_setting(client_uuid=link.matias_client_uuid, setting_id=setting_id, value=value)
        self.record_attempt(company=company, operation="SETTING", response=response, method="PUT", successful=response["ok"])
        if not response["ok"]:
            raise CompanyValidationError(response.get("error") or "No se pudo actualizar la configuración del proveedor.")
        return sanitized_payload(response["data"])


def refresh_company_onboarding_status(company, *, link=None, has_resolutions=None):
    """Promueve a READY_TO_INVOICE cuando la empresa está activa, vinculada y con resolución vigente."""
    if (
        company.onboarding_status == Company.ONBOARDING_READY_TO_INVOICE
        or company.local_status != Company.LOCAL_ACTIVE
        or company.archived_at
    ):
        return company
    if link is None:
        link = company.provider_links.filter(
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            environment=company.environment,
        ).first()
    if (
        not link
        or link.provider_status != CompanyProviderLink.STATUS_REGISTERED
        or not link.enabled_in_provider
        or not link.matias_client_uuid
    ):
        return company
    if has_resolutions is None:
        from apps.invoicing.models import NumberingRangeSnapshot

        snapshot = NumberingRangeSnapshot.objects.filter(
            company=company,
            environment=company.environment,
            kind=NumberingRangeSnapshot.KIND_RESOLUTIONS,
            success=True,
        ).first()
        resolutions = (snapshot.payload or {}).get("resolutions", []) if snapshot else []
        has_resolutions = any(item.get("active") for item in resolutions)
    if has_resolutions:
        company.onboarding_status = Company.ONBOARDING_READY_TO_INVOICE
        company.save(update_fields=["onboarding_status", "updated_at"])
    return company


def search_companies(queryset, params):
    search = str(params.get("search") or "").strip()
    if search:
        queryset = queryset.filter(Q(legal_name__icontains=search) | Q(nit__icontains=search) | Q(email__icontains=search))
    if params.get("local_status"):
        queryset = queryset.filter(local_status=params["local_status"])
    if params.get("onboarding_status"):
        queryset = queryset.filter(onboarding_status=params["onboarding_status"])
    if params.get("environment"):
        queryset = queryset.filter(environment=params["environment"])
    if params.get("provider_status"):
        queryset = queryset.filter(provider_links__provider_status=params["provider_status"])
    return queryset.distinct()
