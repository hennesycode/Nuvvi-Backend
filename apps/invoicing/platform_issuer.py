"""Gestión del emisor propio de NUVVI (Casa de Software en MATIAS).

Reglas arquitectónicas clave:
- El emisor propio (``Company.is_platform_issuer=True``) factura en el contexto de la
  cuenta principal de Casa de Software en MATIAS: **sin ``client_uuid``**.
- Nunca se crea a sí mismo como cliente/subcuenta en MATIAS.
- No requiere inventario (``skip_inventory_deduction=True``).
- No tiene límite local de documentos ni suscripción comercial, pero cada documento
  validado sí se contabiliza localmente y consume directamente de la bolsa global
  del plan Casa de Software en MATIAS (``GET /memberships/summary`` sin ``client_uuid``).
"""
from __future__ import annotations

from decimal import Decimal
import logging
import uuid

logger = logging.getLogger(__name__)

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.audit.services import write_audit_log
from apps.companies.models import Company
from apps.dian.matias_service import decrypt_secret, get_connection, is_token_expired, matias_request
from apps.subscriptions.matias_quota_service import fetch_software_house_pool_summary

from .models import ElectronicNote, SalesInvoice, SalesInvoiceLine, SalesInvoiceLineTax, SalesInvoicePayment
from .money import compute_document

DEFAULT_PLATFORM_ISSUER_PROFILE = {
    "legal_name": "Maria Paula Ramirez Ortegon",
    "trade_name": "NUVVI",
    "nit": "1006116883",
    "identity_document_code": "CC",
    "identity_document_name": "Cédula de ciudadanía",
    "organization_type_name": "Persona natural",
    "address": "Carrera 6 33 33",
    "mobile": "",
    "email": "facturacion@nuvvi.cloud",
    "owner_first_name": "Maria Paula",
    "owner_last_name": "Ramirez Ortegon",
    "notes": "Emisor principal Casa de Software NUVVI — Villavicencio, Meta, Colombia.",
}


def resolve_platform_environment(environment: str | None = None) -> str:
    env = (environment or getattr(settings, "DIAN_ENVIRONMENT", "sandbox") or "sandbox").strip().lower()
    return "production" if env == "production" else "sandbox"


def get_platform_issuer_company(environment: str | None = None) -> Company | None:
    env = resolve_platform_environment(environment)
    return (
        Company.objects.filter(
            environment=env,
            is_platform_issuer=True,
            archived_at__isnull=True,
        )
        .order_by("created_at")
        .first()
    )


def get_or_init_platform_issuer(environment: str | None = None, *, actor=None) -> tuple[Company, bool]:
    """Obtiene o inicializa localmente el emisor Casa de Software (sin crear subcuenta en MATIAS)."""
    env = resolve_platform_environment(environment)
    existing = get_platform_issuer_company(env)
    if existing:
        return existing, False

    conn = get_connection(env)
    nit = (conn.external_company_nit or DEFAULT_PLATFORM_ISSUER_PROFILE["nit"]).strip()
    legal_name = (conn.external_company_name or DEFAULT_PLATFORM_ISSUER_PROFILE["legal_name"]).strip()
    email = (
        conn.account_main_email
        or conn.account_email
        or conn.authenticated_user_email
        or DEFAULT_PLATFORM_ISSUER_PROFILE["email"]
    ).strip().lower()

    # Check if a local row with same NIT/email already exists in this environment
    conflict = Company.objects.filter(environment=env, nit=nit, archived_at__isnull=True).first()
    if conflict:
        if not conflict.is_platform_issuer:
            conflict.is_platform_issuer = True
            conflict.save(update_fields=["is_platform_issuer", "updated_at"])
        return conflict, False

    # Avoid unique email collision in the same environment
    if Company.objects.filter(environment=env, email__iexact=email).exists():
        email = f"casa-software-{env}@nuvvi.cloud"

    company = Company.objects.create(
        tenant=None,
        environment=env,
        is_platform_issuer=True,
        legal_name=legal_name,
        trade_name=DEFAULT_PLATFORM_ISSUER_PROFILE["trade_name"],
        nit=nit,
        email=email,
        owner_first_name=DEFAULT_PLATFORM_ISSUER_PROFILE["owner_first_name"],
        owner_last_name=DEFAULT_PLATFORM_ISSUER_PROFILE["owner_last_name"],
        owner_user=actor if actor and getattr(actor, "is_superuser", False) else None,
        identity_document_code=DEFAULT_PLATFORM_ISSUER_PROFILE["identity_document_code"],
        identity_document_name=DEFAULT_PLATFORM_ISSUER_PROFILE["identity_document_name"],
        organization_type_name=DEFAULT_PLATFORM_ISSUER_PROFILE["organization_type_name"],
        country_id="",
        department_id="",
        city_id="",
        address=DEFAULT_PLATFORM_ISSUER_PROFILE["address"],
        mobile=DEFAULT_PLATFORM_ISSUER_PROFILE["mobile"],
        notes=DEFAULT_PLATFORM_ISSUER_PROFILE["notes"],
        local_status=Company.LOCAL_ACTIVE,
        onboarding_status=Company.ONBOARDING_TAX_INFORMATION_PENDING,
        created_by=actor if actor else None,
    )
    return company, True


def _extract_company_payload(raw_data: dict) -> dict:
    """Extrae de forma segura el objeto de empresa devuelto por GET /api/ubl2.1/company."""
    if not isinstance(raw_data, dict):
        return {}
    records = raw_data.get("dataRecords")
    if isinstance(records, dict):
        inner = records.get("data")
        if isinstance(inner, dict):
            return inner
        if isinstance(inner, list) and inner and isinstance(inner[0], dict):
            return inner[0]
        return records
    if isinstance(raw_data.get("data"), dict):
        return raw_data["data"]
    if isinstance(raw_data.get("company"), dict):
        return raw_data["company"]
    return raw_data


def _str_id(value) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, dict):
        return str(value.get("id") or value.get("code") or "")
    return str(value).strip()


def _str_name(value) -> str:
    if isinstance(value, dict):
        return str(value.get("name") or value.get("description") or "")
    return str(value or "").strip()


def _str_code(value) -> str:
    if isinstance(value, dict):
        return str(value.get("code") or "")
    return str(value or "").strip()


def _find_catalog_item(items: list, item_id: str) -> dict | None:
    if not item_id or not isinstance(items, list):
        return None
    target = str(item_id).strip()
    for row in items:
        if not isinstance(row, dict):
            continue
        if str(row.get("id") or "").strip() == target:
            return row
    return None


def _item_label(item: dict | None) -> str:
    if not isinstance(item, dict):
        return ""
    return str(
        item.get("name")
        or item.get("description")
        or item.get("document_name")
        or item.get("type_organization")
        or item.get("regime")
        or ""
    ).strip()


def _item_code(item: dict | None) -> str:
    if not isinstance(item, dict):
        return ""
    return str(item.get("code") or item.get("abbreviation") or "").strip()


def apply_catalog_labels_from_ids(company: Company, env: str, updates: list[str] | None = None) -> list[str]:
    """Enriquece IDs numéricos de MATIAS con sus códigos y nombres oficiales del catálogo sincronizado."""
    from apps.companies.serializers import fetch_catalogs

    changed = updates if updates is not None else []
    try:
        catalogs = fetch_catalogs(env)
    except Exception:
        return changed

    mappings = (
        ("identity_document_id", "identity_document_code", "identity_document_name", catalogs.get("identity_documents") or []),
        ("organization_type_id", "organization_type_code", "organization_type_name", catalogs.get("organization_types") or []),
        ("accounting_regime_id", "accounting_regime_code", "accounting_regime_name", catalogs.get("accounting_regimes") or []),
        ("fiscal_regime_id", "fiscal_regime_code", "fiscal_regime_name", catalogs.get("fiscal_regimes") or []),
    )
    for id_field, code_field, name_field, rows in mappings:
        raw_id = getattr(company, id_field, "")
        match = _find_catalog_item(rows, raw_id)
        if not match:
            continue
        code = _item_code(match)
        name = _item_label(match)
        if code and getattr(company, code_field) != code:
            setattr(company, code_field, code)
            if code_field not in changed:
                changed.append(code_field)
        if name and getattr(company, name_field) != name:
            setattr(company, name_field, name)
            if name_field not in changed:
                changed.append(name_field)
    return changed


def sync_platform_issuer_from_matias(environment: str | None = None, *, actor=None) -> dict:
    """Sincroniza los datos fiscales de la cuenta principal Casa de Software desde MATIAS (sin client_uuid)."""
    env = resolve_platform_environment(environment)
    company, _ = get_or_init_platform_issuer(env, actor=actor)
    conn = get_connection(env)

    if not conn.enabled or not conn.base_url or not conn.encrypted_access_token or is_token_expired(conn):
        return {
            "synced": False,
            "environment": env,
            "reason": "La conexión con MATIAS no está habilitada o el token no está vigente.",
            "company": serialize_platform_issuer(company),
        }

    token = decrypt_secret(conn.encrypted_access_token)
    # Llamada oficial GET /company SIN client_uuid -> devuelve la cuenta principal Casa de Software
    resp = matias_request(conn, "/company", method="GET", token=token, timeout=15)
    if not resp.get("ok"):
        write_audit_log(
            actor=actor,
            action="platform_issuer_matias_sync_failed",
            entity="companies.Company",
            entity_id=company.id,
            status=AuditLog.STATUS_WARNING,
            message="No se pudo consultar GET /company en MATIAS para la Casa de Software.",
            error_message=str(resp.get("error") or f"HTTP {resp.get('status_code')}"),
            metadata={"environment": env, "status_code": resp.get("status_code")},
        )
        return {
            "synced": False,
            "environment": env,
            "status_code": resp.get("status_code"),
            "reason": str(resp.get("error") or "No se pudo consultar los datos de la cuenta principal en MATIAS."),
            "company": serialize_platform_issuer(company),
        }

    payload = _extract_company_payload(resp.get("data") or {})
    if not payload:
        return {
            "synced": False,
            "environment": env,
            "reason": "MATIAS respondió sin estructura de empresa reconocible.",
            "company": serialize_platform_issuer(company),
        }

    updates: list[str] = []

    def apply(field: str, value: str, *, allow_empty: bool = False):
        val = str(value or "").strip()
        if not val and not allow_empty:
            return
        if getattr(company, field) != val:
            setattr(company, field, val)
            updates.append(field)

    legal_name = payload.get("company_name") or payload.get("legal_name") or payload.get("name") or ""
    trade_name = payload.get("trade_name") or ""
    raw_nit = payload.get("dni") or payload.get("nit") or payload.get("identification_number") or ""
    nit_digits = "".join(ch for ch in str(raw_nit) if ch.isdigit())
    dv = str(payload.get("dv") or payload.get("verification_digit") or "").strip()
    email = str(payload.get("email") or "").strip().lower()
    address = str(payload.get("address") or "").strip()
    mobile = str(payload.get("mobile") or payload.get("phone") or "").strip()
    phone = str(payload.get("phone") or "").strip()

    apply("legal_name", legal_name)
    if trade_name:
        apply("trade_name", trade_name)
    if nit_digits:
        if not Company.objects.filter(environment=env, nit=nit_digits).exclude(pk=company.pk).exists():
            apply("nit", nit_digits)
    if dv:
        apply("verification_digit", dv[:2])
    if email and not Company.objects.filter(environment=env, email__iexact=email).exclude(pk=company.pk).exists():
        apply("email", email)
    apply("address", address)
    apply("mobile", mobile)
    if phone:
        apply("phone", phone)

    # Catalog IDs/codes/names directly as returned by MATIAS (never invented)
    id_doc = payload.get("identity_document") or payload.get("type_document_identification")
    apply("identity_document_id", _str_id(payload.get("identity_document_id") or payload.get("type_document_identification_id") or id_doc))
    apply("identity_document_code", _str_code(id_doc))
    apply("identity_document_name", _str_name(id_doc))

    org = payload.get("type_organization") or payload.get("organization_type")
    apply("organization_type_id", _str_id(payload.get("type_organization_id") or payload.get("organization_type_id") or org))
    apply("organization_type_code", _str_code(org))
    apply("organization_type_name", _str_name(org))

    acc_reg = payload.get("tax_regime") or payload.get("accounting_regime") or payload.get("type_regime")
    apply("accounting_regime_id", _str_id(payload.get("tax_regime_id") or payload.get("accounting_regime_id") or payload.get("type_regime_id") or acc_reg))
    apply("accounting_regime_code", _str_code(acc_reg))
    apply("accounting_regime_name", _str_name(acc_reg))

    fisc_reg = payload.get("tax_level") or payload.get("fiscal_regime") or payload.get("type_liability")
    apply("fiscal_regime_id", _str_id(payload.get("tax_level_id") or payload.get("fiscal_regime_id") or payload.get("type_liability_id") or fisc_reg))
    apply("fiscal_regime_code", _str_code(fisc_reg))
    apply("fiscal_regime_name", _str_name(fisc_reg))

    apply("country_id", _str_id(payload.get("country_id") or payload.get("country")))
    apply("department_id", _str_id(payload.get("department_id") or payload.get("department")))
    apply("city_id", _str_id(payload.get("city_id") or payload.get("municipality_id") or payload.get("city")))

    # Cross-reference numeric IDs returned by GET /company against synced MATIAS catalogs
    apply_catalog_labels_from_ids(company, env, updates)

    if updates:
        updates.append("updated_at")
        company.save(update_fields=updates)

    # Also update cached external identifiers on MatiasConnection without overwriting secrets
    conn_updates: list[str] = []
    if legal_name and conn.external_company_name != str(legal_name)[:255]:
        conn.external_company_name = str(legal_name)[:255]
        conn_updates.append("external_company_name")
    if nit_digits and conn.external_company_nit != nit_digits[:50]:
        conn.external_company_nit = nit_digits[:50]
        conn_updates.append("external_company_nit")
    if conn_updates:
        conn.save(update_fields=conn_updates)

    write_audit_log(
        actor=actor,
        action="platform_issuer_matias_synced",
        entity="companies.Company",
        entity_id=company.id,
        status=AuditLog.STATUS_SUCCESS,
        message="Datos de la cuenta principal Casa de Software sincronizados desde MATIAS.",
        metadata={"environment": env, "updated_fields": updates},
    )

    return {
        "synced": True,
        "environment": env,
        "updated_fields": updates,
        "company": serialize_platform_issuer(company),
    }


def serialize_platform_issuer(company: Company) -> dict:
    return {
        "id": str(company.id),
        "environment": company.environment,
        "is_platform_issuer": company.is_platform_issuer,
        "legal_name": company.legal_name,
        "trade_name": company.trade_name,
        "nit": company.nit,
        "verification_digit": company.verification_digit,
        "email": company.email,
        "owner_first_name": company.owner_first_name,
        "owner_last_name": company.owner_last_name,
        "identity_document_id": company.identity_document_id,
        "identity_document_code": company.identity_document_code,
        "identity_document_name": company.identity_document_name,
        "organization_type_id": company.organization_type_id,
        "organization_type_code": company.organization_type_code,
        "organization_type_name": company.organization_type_name,
        "accounting_regime_id": company.accounting_regime_id,
        "accounting_regime_code": company.accounting_regime_code,
        "accounting_regime_name": company.accounting_regime_name,
        "fiscal_regime_id": company.fiscal_regime_id,
        "fiscal_regime_code": company.fiscal_regime_code,
        "fiscal_regime_name": company.fiscal_regime_name,
        "country_id": company.country_id,
        "department_id": company.department_id,
        "city_id": company.city_id,
        "address": company.address,
        "mobile": company.mobile,
        "phone": company.phone,
        "notes": company.notes,
        "local_status": company.local_status,
        "onboarding_status": company.onboarding_status,
        "updated_at": company.updated_at.isoformat() if company.updated_at else None,
        "is_iva_responsible": is_platform_issuer_iva_responsible(company),
    }


def is_platform_issuer_iva_responsible(company: Company) -> bool:
    code = str(company.accounting_regime_code or "").strip()
    name = str(company.accounting_regime_name or "").lower()
    if code == "48":
        return True
    if code == "49" or "no responsable de iva" in name:
        return False
    if "responsable de iva" in name:
        return True
    return False


def get_platform_pool_summary(environment: str | None = None) -> dict:
    """Resumen de consumo propio (sin límite local) y bolsa global Casa de Software en MATIAS."""
    env = resolve_platform_environment(environment)
    company, _ = get_or_init_platform_issuer(env)
    pool = fetch_software_house_pool_summary(env)

    inv_qs = SalesInvoice.objects.filter(company=company)
    note_qs = ElectronicNote.objects.filter(company=company)

    inv_validated = inv_qs.filter(status=SalesInvoice.STATUS_VALIDATED).count()
    inv_draft = inv_qs.filter(status=SalesInvoice.STATUS_DRAFT).count()
    inv_pending = inv_qs.filter(
        status__in=(SalesInvoice.STATUS_PREPARED, SalesInvoice.STATUS_SENDING, SalesInvoice.STATUS_PENDING, SalesInvoice.STATUS_UNCERTAIN)
    ).count()
    inv_rejected = inv_qs.filter(status=SalesInvoice.STATUS_REJECTED).count()

    nc_validated = note_qs.filter(note_type=ElectronicNote.TYPE_CREDIT, status=ElectronicNote.STATUS_VALIDATED).count()
    nd_validated = note_qs.filter(note_type=ElectronicNote.TYPE_DEBIT, status=ElectronicNote.STATUS_VALIDATED).count()

    return {
        "environment": env,
        "platform_has_limit": False,
        "uses_client_uuid": False,
        "requires_inventory": False,
        "company": serialize_platform_issuer(company),
        "local_usage": {
            "invoices_validated": inv_validated,
            "invoices_draft": inv_draft,
            "invoices_pending": inv_pending,
            "invoices_rejected": inv_rejected,
            "credit_notes_validated": nc_validated,
            "debit_notes_validated": nd_validated,
            "total_documents_consumed": inv_validated + nc_validated + nd_validated,
        },
        "matias_pool": pool,
    }


def _payment_method_to_dian_means(selected_method_key: str) -> int:
    key = (selected_method_key or "").lower()
    if key in ("pse", "bancolombia_transfer", "bank_transfer", "nequi", "daviplata", "qr"):
        return 47  # Transferencia débito bancaria (catálogo medios DIAN)
    if key in ("visa", "mastercard", "amex", "card"):
        return 48  # Tarjeta Crédito
    if key in ("cash", "efectivo"):
        return 10  # Efectivo
    return 47  # Transferencia / pago electrónico por defecto


def _wompi_method_to_dian_means(selected_method_key: str) -> int:
    key = (selected_method_key or "").lower()
    if key in ("pse", "bancolombia_transfer", "nequi", "daviplata", "qr"):
        return 47  # Transferencia débito bancaria (catálogo medios DIAN)
    if key in ("visa", "mastercard", "amex", "card"):
        return 48  # Tarjeta Crédito
    return 10  # Efectivo / default estándar


def subscription_blocks_electronic_invoice(invoice: SalesInvoice) -> tuple[bool, int | None]:
    """Verifica si una factura está asociada a una suscripción marcada sin factura electrónica."""
    snapshot = invoice.customer_snapshot if isinstance(invoice.customer_snapshot, dict) else {}
    raw_sub_id = snapshot.get("subscription_id")
    if not raw_sub_id:
        return False, None
    try:
        sub_id = int(raw_sub_id)
    except (TypeError, ValueError):
        return False, None
    from apps.subscriptions.models import Subscription

    sub = Subscription.objects.filter(pk=sub_id).only("id", "requires_electronic_invoice").first()
    if sub is not None and not sub.requires_electronic_invoice:
        return True, sub.id
    return False, sub_id


def _log_subscription_invoice_skipped(*, subscription, reference: str, payment_id: int | None = None, actor=None, source: str = ""):
    from apps.subscriptions.models import SubscriptionHistory

    write_audit_log(
        actor=actor,
        tenant=subscription.tenant if subscription else None,
        action="platform_subscription_invoice_skipped",
        entity="subscriptions.Subscription",
        entity_id=None,
        status=AuditLog.STATUS_SUCCESS,
        message=f"Factura electrónica omitida para suscripción #{subscription.id} (configurada sin facturación electrónica).",
        metadata={
            "subscription_id": subscription.id,
            "payment_id": payment_id,
            "reference": reference,
            "source": source,
        },
    )
    SubscriptionHistory.objects.create(
        subscription=subscription,
        actor=actor,
        action="electronic_invoice_skipped",
        from_status=subscription.status,
        to_status=subscription.status,
        details={
            "payment_id": payment_id,
            "reference": reference,
            "source": source,
            "reason": "Suscripción configurada sin facturación electrónica.",
        },
    )


def _normalize_matias_mobile(raw_value: str | None) -> str:
    """Normaliza teléfono para MATIAS: solo dígitos, sin '+', sin duplicar '57' y entre 7 y 15 dígitos."""
    digits = "".join(ch for ch in str(raw_value or "") if ch.isdigit())
    if digits.startswith("57") and len(digits) == 12:
        digits = digits[2:]
    if 7 <= len(digits) <= 15:
        return digits
    return ""


def _norm_lookup_text(value: str | None) -> str:
    import unicodedata

    raw = unicodedata.normalize("NFKD", str(value or "").strip().lower())
    return " ".join("".join(ch for ch in raw if not unicodedata.combining(ch)).split())


def _resolve_matias_customer_fiscal_ids(
    env: str,
    *,
    doc_type: str,
    department_name: str,
    city_name: str,
    customer_company: Company | None = None,
) -> dict[str, str]:
    """Resuelve IDs fiscales reales del adquiriente usando la ficha sincronizada y catálogos MATIAS.

    Nunca inventa IDs: si un dato no existe en catálogos ni en la empresa, queda vacío
    para que las validaciones fail-closed de prepare_invoice lo reporten claramente.
    """
    result = {
        "identity_document_id": str(getattr(customer_company, "identity_document_id", "") or "").strip(),
        "country_id": str(getattr(customer_company, "country_id", "") or "").strip(),
        "department_id": str(getattr(customer_company, "department_id", "") or "").strip(),
        "city_id": str(getattr(customer_company, "city_id", "") or "").strip(),
        "tax_regime_id": str(getattr(customer_company, "accounting_regime_id", "") or "").strip(),
        "tax_level_id": str(getattr(customer_company, "fiscal_regime_id", "") or "").strip(),
    }

    if all(result[k] for k in ("identity_document_id", "country_id", "city_id")):
        return result

    try:
        from apps.companies.serializers import fetch_catalogs

        catalogs = fetch_catalogs(env)
    except Exception as exc:
        logger.warning("Could not load MATIAS catalogs for invoice snapshot env=%s error=%s", env, exc)
        return result

    # 1. Tipo de documento
    if not result["identity_document_id"] and doc_type:
        doc_code_map = {"NIT": "31", "CC": "13", "CE": "22", "TI": "12", "PP": "41", "DIE": "47"}
        expected_code = doc_code_map.get(doc_type.upper(), "")
        for row in catalogs.get("identity_documents") or []:
            abbr = str(row.get("abbreviation") or "").strip().upper()
            code = str(row.get("code") or "").strip()
            if (abbr and abbr == doc_type.upper()) or (expected_code and code == expected_code):
                row_id = str(row.get("id") or "").strip()
                if row_id:
                    result["identity_document_id"] = row_id
                    break

    # 2. País (Colombia)
    if not result["country_id"]:
        for row in catalogs.get("countries") or []:
            cname = _norm_lookup_text(row.get("country_name") or row.get("name") or "")
            abbr = str(row.get("abbreviation_A2") or row.get("code") or "").strip().upper()
            if cname == "colombia" or abbr == "CO":
                row_id = str(row.get("id") or "").strip()
                if row_id:
                    result["country_id"] = row_id
                    break

    # 3. Departamento
    target_dept = _norm_lookup_text(department_name)
    if not result["department_id"] and target_dept:
        for row in catalogs.get("departments") or []:
            dname = _norm_lookup_text(row.get("name_department") or row.get("name") or row.get("label") or "")
            if dname and (dname == target_dept or target_dept in dname or dname in target_dept):
                row_id = str(row.get("id") or "").strip()
                if row_id:
                    result["department_id"] = row_id
                    break

    # 4. Municipio / Ciudad (prioriza coincidencia dentro del departamento resuelto)
    target_city = _norm_lookup_text(city_name)
    if not result["city_id"] and target_city:
        cities = catalogs.get("cities") or []
        exact_matches: list[dict] = []
        dept_matches: list[dict] = []
        for row in cities:
            cname = _norm_lookup_text(row.get("name_city") or row.get("name") or row.get("label") or "")
            if not cname:
                continue
            if cname == target_city:
                exact_matches.append(row)
                row_dept = str(row.get("department_id") or "").strip()
                if result["department_id"] and row_dept == result["department_id"]:
                    dept_matches.append(row)
        chosen = dept_matches[0] if dept_matches else (exact_matches[0] if len(exact_matches) == 1 else None)
        if chosen is None and exact_matches and not result["department_id"]:
            chosen = exact_matches[0]
        if chosen:
            row_id = str(chosen.get("id") or "").strip()
            if row_id:
                result["city_id"] = row_id
            if not result["department_id"] and chosen.get("department_id"):
                result["department_id"] = str(chosen.get("department_id")).strip()

    return result


def _auto_emit_platform_invoice(
    invoice: SalesInvoice,
    *,
    platform_company: Company,
    customer_snapshot: dict,
    email: str,
    reference: str,
    actor=None,
    document_number: int | None = None,
) -> SalesInvoice:
    try:
        from .emission import emission_enabled_for, process_attempt, start_emission
        from .fiscal import (
            fetch_resolutions,
            latest_preparation,
            prepare_invoice,
            resolve_next_free_document_number,
        )
        from .models import InvoiceEmissionAttempt, InvoiceFiscalPreparation

        if not emission_enabled_for(platform_company):
            logger.warning(
                "Platform invoice auto-emit skipped ref=%s reason=emission_disabled env=%s",
                reference,
                platform_company.environment,
            )
            write_audit_log(
                actor=actor,
                action="platform_subscription_invoice_auto_emit_deferred",
                entity="invoicing.SalesInvoice",
                entity_id=None,
                status=AuditLog.STATUS_WARNING,
                message=f"Factura {reference} quedó en borrador: emisión deshabilitada en {platform_company.environment}.",
                metadata={"invoice_id": str(invoice.id), "reference": reference, "reason": "emission_disabled"},
            )
            return invoice

        res_data = fetch_resolutions(platform_company, sync=False)
        active_res = next((r for r in (res_data.get("resolutions") or []) if r.get("active")), None)
        if not active_res:
            logger.warning(
                "Platform invoice auto-emit skipped ref=%s reason=no_active_resolution env=%s",
                reference,
                platform_company.environment,
            )
            write_audit_log(
                actor=actor,
                action="platform_subscription_invoice_auto_emit_deferred",
                entity="invoicing.SalesInvoice",
                entity_id=None,
                status=AuditLog.STATUS_WARNING,
                message=f"Factura {reference} quedó en borrador: sin resolución activa en {platform_company.environment}.",
                metadata={"invoice_id": str(invoice.id), "reference": reference, "reason": "no_active_resolution"},
            )
            return invoice

        if not customer_snapshot.get("identity_document_id") or not customer_snapshot.get("city_id"):
            missing = []
            if not customer_snapshot.get("identity_document_id"):
                missing.append("identity_document_id")
            if not customer_snapshot.get("city_id"):
                missing.append("city_id")
            logger.warning(
                "Platform invoice auto-emit skipped ref=%s reason=missing_fiscal_ids missing=%s",
                reference,
                missing,
            )
            write_audit_log(
                actor=actor,
                action="platform_subscription_invoice_prep_blocked",
                entity="invoicing.SalesInvoice",
                entity_id=None,
                status=AuditLog.STATUS_WARNING,
                message=f"Factura {reference} quedó en borrador: faltan datos fiscales del adquiriente ({', '.join(missing)}).",
                metadata={"invoice_id": str(invoice.id), "reference": reference, "missing": missing},
            )
            return invoice

        # Serializa reserva de consecutivo + preparación + creación del intento en una sola
        # transacción atómica (bloqueando emisor y factura). Así webhook y polling nunca pueden
        # invalidar la preparación de otro proceso ni reservar el mismo consecutivo.
        attempt_to_process = None
        with transaction.atomic():
            locked_company = Company.objects.select_for_update().get(pk=platform_company.pk)
            locked_inv = SalesInvoice.objects.select_for_update().get(pk=invoice.pk)

            if locked_inv.status == SalesInvoice.STATUS_VALIDATED:
                return locked_inv

            active_attempt = (
                locked_inv.emission_attempts.filter(
                    status__in=(InvoiceEmissionAttempt.STATUS_QUEUED, InvoiceEmissionAttempt.STATUS_SENDING)
                )
                .order_by("-attempt_number")
                .first()
            )
            if active_attempt is not None:
                logger.info(
                    "Platform invoice already has active attempt ref=%s invoice=%s attempt=%s status=%s",
                    reference,
                    locked_inv.id,
                    active_attempt.id,
                    active_attempt.status,
                )
                return locked_inv

            if locked_inv.status == SalesInvoice.STATUS_UNCERTAIN:
                return locked_inv

            # Reuse a valid existing PREPARED snapshot directly when no explicit new document_number is forced
            if locked_inv.status == SalesInvoice.STATUS_PREPARED and document_number is None:
                existing_prep = latest_preparation(locked_inv)
                existing_doc_num = (existing_prep.payload or {}).get("document_number") if existing_prep else None
                if (
                    existing_prep is not None
                    and existing_prep.invoice_version == locked_inv.version
                    and existing_doc_num is not None
                ):
                    attempt_to_process = start_emission(locked_inv, existing_prep, actor=actor)
                else:
                    locked_inv.status = SalesInvoice.STATUS_DRAFT
                    locked_inv.save(update_fields=["status", "updated_at"])
            elif locked_inv.status == SalesInvoice.STATUS_PREPARED and document_number is not None:
                existing_prep = latest_preparation(locked_inv)
                existing_doc_num = (existing_prep.payload or {}).get("document_number") if existing_prep else None
                if (
                    existing_prep is not None
                    and existing_prep.invoice_version == locked_inv.version
                    and str(existing_doc_num or "") == str(document_number)
                ):
                    attempt_to_process = start_emission(locked_inv, existing_prep, actor=actor)
                else:
                    locked_inv.status = SalesInvoice.STATUS_DRAFT
                    locked_inv.save(update_fields=["status", "updated_at"])

            if attempt_to_process is None:
                effective_doc_number = document_number
                if effective_doc_number is None:
                    next_info = resolve_next_free_document_number(
                        locked_company,
                        active_res,
                        exclude_invoice_id=locked_inv.pk,
                    )
                    if not next_info.get("ok"):
                        logger.warning(
                            "Platform invoice auto-emit deferred ref=%s reason=%s error=%s",
                            reference,
                            next_info.get("reason"),
                            next_info.get("error"),
                        )
                        write_audit_log(
                            actor=actor,
                            action="platform_subscription_invoice_auto_emit_deferred",
                            entity="invoicing.SalesInvoice",
                            entity_id=None,
                            status=AuditLog.STATUS_WARNING,
                            message=f"Factura {reference} quedó en borrador: no se pudo confirmar el próximo consecutivo libre ({next_info.get('reason')}).",
                            error_message=str(next_info.get("error") or "")[:300],
                            metadata={"invoice_id": str(locked_inv.id), "reference": reference, "reason": next_info.get("reason")},
                        )
                        return locked_inv
                    effective_doc_number = int(next_info["document_number"])
                    logger.info(
                        "Platform invoice selected next free consecutive ref=%s prefix=%s number=%s max_local=%s max_remote=%s",
                        reference,
                        next_info.get("prefix") or "",
                        effective_doc_number,
                        next_info.get("max_local"),
                        next_info.get("max_remote"),
                    )

                prep = prepare_invoice(
                    locked_inv,
                    resolution_id=active_res["id"],
                    user=actor,
                    send_email=bool(email),
                    graphic_representation=True,
                    document_number=effective_doc_number,
                )
                if prep.get("prepared"):
                    preparation = InvoiceFiscalPreparation.objects.get(pk=prep["preparation_id"])
                    attempt_to_process = start_emission(locked_inv, preparation, actor=actor)
                else:
                    blocking = prep.get("blocking") or []
                    logger.warning(
                        "Platform invoice prep blocked ref=%s invoice=%s blocking=%s",
                        reference,
                        locked_inv.id,
                        blocking,
                    )
                    write_audit_log(
                        actor=actor,
                        action="platform_subscription_invoice_prep_blocked",
                        entity="invoicing.SalesInvoice",
                        entity_id=None,
                        status=AuditLog.STATUS_WARNING,
                        message=f"Factura {reference} bloqueada en preparación fiscal: {' | '.join(str(b) for b in blocking[:3])}",
                        metadata={"invoice_id": str(locked_inv.id), "reference": reference, "blocking": blocking},
                    )
                    return locked_inv

        # Transmisión HTTP hacia MATIAS FUERA del bloqueo de base de datos
        if attempt_to_process is not None:
            process_attempt(attempt_to_process.id, actor=actor)
            invoice.refresh_from_db()
    except Exception as exc:  # noqa: BLE001 - fail-closed: factura queda lista en borrador
        write_audit_log(
            actor=actor,
            action="platform_subscription_invoice_auto_emit_deferred",
            entity="invoicing.SalesInvoice",
            entity_id=None,
            status=AuditLog.STATUS_WARNING,
            message=f"Factura {reference} quedó en borrador lista para emisión manual.",
            error_message=str(exc)[:300],
            metadata={"invoice_id": str(invoice.id)},
        )
    return invoice


def create_subscription_invoice_for_order(
    order,
    *,
    auto_emit: bool = True,
    actor=None,
    document_number: int | None = None,
) -> SalesInvoice | None:
    """Crea la factura electrónica de NUVVI (Casa de Software) por el pago de una suscripción Wompi.

    Respeta estrictamente las compuertas fail-closed de MATIAS/DIAN:
    - Si la suscripción asociada tiene ``requires_electronic_invoice=False``, no genera ni envía factura.
    - Si la emisión no está habilitada o faltan datos/resolución, queda como borrador lista en /admin/facturacion.
    - Nunca asume IVA 19% si el emisor Persona Natural no figura como Responsable de IVA (48).
    """
    subscription = getattr(order, "provisioned_subscription", None)
    if subscription is not None and not subscription.requires_electronic_invoice:
        _log_subscription_invoice_skipped(
            subscription=subscription,
            reference=order.reference,
            actor=actor,
            source="wompi_subscription_checkout",
        )
        return None

    env = resolve_platform_environment(order.environment)
    company, _ = get_or_init_platform_issuer(env, actor=actor)

    billing = order.billing_data or {}
    doc_type = str(billing.get("document_type") or "NIT").upper()
    doc_num = "".join(ch for ch in str(billing.get("document_number") or "") if ch.isdigit())
    legal_name = str(billing.get("legal_name") or "Cliente Nuvvi").strip()[:255]
    email = str(billing.get("email") or "").strip().lower()
    phone = "".join(ch for ch in str(billing.get("phone") or "") if ch.isdigit())[-10:]
    address = str(billing.get("address") or "").strip()[:255]
    person_type = str(billing.get("person_type") or "juridica").lower()
    department_name = str(billing.get("department") or "").strip()
    city_name = str(billing.get("city") or "").strip()
    customer_company = getattr(order, "provisioned_company", None)

    resolved_ids = _resolve_matias_customer_fiscal_ids(
        env,
        doc_type=doc_type,
        department_name=department_name,
        city_name=city_name,
        customer_company=customer_company,
    )

    existing = SalesInvoice.objects.filter(
        company=company,
        customer_snapshot__checkout_order_reference=order.reference,
    ).first()
    if existing is not None:
        if existing.status == SalesInvoice.STATUS_UNCERTAIN and auto_emit:
            from .emission import resolve_uncertain_invoice_for_retry

            recovery = resolve_uncertain_invoice_for_retry(
                existing,
                actor=actor,
                document_number=document_number,
            )
            existing = recovery["invoice"]
            if recovery["action"] == "reconciled_accepted":
                return existing
            if recovery["action"] == "still_uncertain":
                write_audit_log(
                    actor=actor,
                    action="platform_subscription_invoice_uncertain_kept",
                    entity="invoicing.SalesInvoice",
                    entity_id=None,
                    status=AuditLog.STATUS_WARNING,
                    message=f"Factura {order.reference} permanece Por conciliar ({recovery.get('reason')}). No se reenvió.",
                    metadata={"invoice_id": str(existing.id), "reason": recovery.get("reason")},
                )
                return existing

        if existing.status in (
            SalesInvoice.STATUS_DRAFT,
            SalesInvoice.STATUS_PREPARED,
            SalesInvoice.STATUS_REJECTED,
        ):
            snap = dict(existing.customer_snapshot or {})
            updated_snap = False
            for field in ("identity_document_id", "country_id", "department_id", "city_id", "tax_regime_id", "tax_level_id"):
                if not snap.get(field) and resolved_ids.get(field):
                    snap[field] = resolved_ids[field]
                    updated_snap = True
            clean_mobile = _normalize_matias_mobile(snap.get("mobile") or phone)
            if str(snap.get("mobile") or "") != clean_mobile:
                snap["mobile"] = clean_mobile
                updated_snap = True
            update_fields: list[str] = []
            if updated_snap:
                existing.customer_snapshot = snap
                update_fields.append("customer_snapshot")
                # Si el snapshot cambió y estaba preparada, vuelve a borrador para re-preparar.
                if existing.status == SalesInvoice.STATUS_PREPARED:
                    existing.status = SalesInvoice.STATUS_DRAFT
                    update_fields.append("status")
            if update_fields:
                update_fields.append("updated_at")
                existing.save(update_fields=update_fields)
            if auto_emit:
                existing = _auto_emit_platform_invoice(
                    existing,
                    platform_company=company,
                    customer_snapshot=snap,
                    email=snap.get("email") or email,
                    reference=order.reference,
                    actor=actor,
                    document_number=document_number,
                )
        return existing

    amount_cop = (Decimal(order.amount_in_cents or 0) / Decimal("100")).quantize(Decimal("0.01"))
    if amount_cop <= 0:
        return None

    snapshot = order.wompi_response_snapshot if isinstance(order.wompi_response_snapshot, dict) else {}
    pricing = snapshot.get("pricing") if isinstance(snapshot.get("pricing"), dict) else {}
    plan_cents = int(pricing.get("plan_amount_in_cents") or order.amount_in_cents or 0)
    cert_cents = int(pricing.get("certificate_amount_in_cents") or 0)
    if plan_cents + cert_cents != int(order.amount_in_cents or 0) or plan_cents <= 0:
        plan_cents = int(order.amount_in_cents or 0)
        cert_cents = 0
    plan_amount_cop = (Decimal(plan_cents) / Decimal("100")).quantize(Decimal("0.01"))
    cert_amount_cop = (Decimal(cert_cents) / Decimal("100")).quantize(Decimal("0.01"))

    charge_iva = is_platform_issuer_iva_responsible(company)
    taxes = (
        [{"tax_id": "1", "code": "01", "name": "IVA", "rate": Decimal("19.00"), "fixed_amount": Decimal("0")}]
        if charge_iva
        else []
    )
    cycle_label = "Anual" if order.billing_cycle == "yearly" else "Mensual"

    line_specs = [
        {
            "name": f"Suscripción {order.offer_name} ({cycle_label})",
            "sku": "SAAS-NUVVI",
            "desc": f"Servicio SaaS NUVVI · {order.offer_name} · Ciclo {cycle_label} · Ref. {order.reference}",
            "amount": plan_amount_cop,
        }
    ]
    if cert_amount_cop > 0:
        line_specs.append(
            {
                "name": "Certificado digital anual",
                "sku": "CERT-DIAN-12M",
                "desc": f"Certificado digital de firma electrónica DIAN (vigencia 12 meses) · Ref. {order.reference}",
                "amount": cert_amount_cop,
            }
        )

    line_inputs = [
        {
            "quantity": Decimal("1.00"),
            "unit_price": spec["amount"],
            "price_includes_tax": charge_iva,
            "taxes": taxes,
            "discount_type": "",
            "discount_value": Decimal("0"),
            "tax_behavior": "taxed" if charge_iva else "excluded",
        }
        for spec in line_specs
    ]
    computed = compute_document(line_inputs, {})

    customer_snapshot = {
        "company_name": legal_name,
        "dni": doc_num,
        "email": email,
        "identity_document_id": resolved_ids["identity_document_id"],
        "identity_document_code": doc_type,
        "verification_digit": str(billing.get("verification_digit") or ""),
        "type_organization_id": 1 if person_type == "juridica" else 2,
        "tax_regime_id": resolved_ids["tax_regime_id"] or "2",
        "tax_level_id": resolved_ids["tax_level_id"] or "5",
        "country_id": resolved_ids["country_id"] or "45",
        "department_id": resolved_ids["department_id"],
        "city_id": resolved_ids["city_id"],
        "address": address,
        "department_name": department_name,
        "city_name": city_name,
        "mobile": _normalize_matias_mobile(phone),
        "skip_inventory_deduction": True,
        "source": "wompi_subscription_checkout",
        "checkout_order_reference": order.reference,
        "wompi_transaction_id": order.wompi_transaction_id,
        "subscription_id": subscription.id if subscription is not None else None,
        "requires_electronic_invoice": True,
    }

    created_new = False
    with transaction.atomic():
        from apps.billing.models import CheckoutOrder

        # Serializa la creación de la factura por orden para que webhook y polling
        # nunca creen dos SalesInvoice para el mismo CheckoutOrder.
        CheckoutOrder.objects.select_for_update().get(pk=order.pk)
        already_created = SalesInvoice.objects.select_for_update().filter(
            company=company,
            customer_snapshot__checkout_order_reference=order.reference,
        ).first()
        if already_created is not None:
            invoice = already_created
        else:
            created_new = True
            invoice = SalesInvoice.objects.create(
                company=company,
                customer=None,
                customer_name=legal_name,
                customer_dni=doc_num,
                customer_snapshot=customer_snapshot,
                environment=company.environment,
                status=SalesInvoice.STATUS_DRAFT,
                notes=f"Factura generada automáticamente por pago Wompi {order.reference}.",
                payment_terms=SalesInvoice.PAYMENT_CASH,
                subtotal_gross=computed["subtotal_gross"],
                line_discount_total=computed["line_discount_total"],
                global_discount_total=computed["global_discount_total"],
                subtotal_net=computed["subtotal_net"],
                tax_total=computed["tax_total"],
                total=computed["total"],
                currency=order.currency or "COP",
                client_uuid=uuid.uuid4(),
                quota_state="platform_unlimited",
                inventory_state="skipped",
                created_by=actor,
                version=1,
            )
            for pos, (spec, calc_line) in enumerate(zip(line_specs, computed["lines"])):
                line = SalesInvoiceLine.objects.create(
                    invoice=invoice,
                    product=None,
                    variant=None,
                    product_name=spec["name"][:200],
                    variant_sku=spec["sku"],
                    variant_label="",
                    description=spec["desc"][:500],
                    unit_code="94",
                    unit_name="Unidad",
                    tax_behavior="taxed" if charge_iva else "excluded",
                    quantity=Decimal("1.00"),
                    unit_price=spec["amount"],
                    net_unit_price=calc_line["net_unit_price"],
                    price_includes_tax=charge_iva,
                    gross_amount=calc_line["gross_amount"],
                    discount_percent=Decimal("0"),
                    discount_amount=calc_line["discount_amount"],
                    global_discount_amount=calc_line["global_discount_amount"],
                    net_amount=calc_line["net_amount"],
                    tax_amount=calc_line["tax_amount"],
                    total=calc_line["total"],
                    position=pos,
                )
                for tax in calc_line["taxes"]:
                    SalesInvoiceLineTax.objects.create(
                        line=line,
                        tax_id=tax["tax_id"],
                        code=tax["code"],
                        name=tax["name"],
                        rate=tax["rate"],
                        kind=tax["kind"],
                        taxable_base=tax["taxable_base"],
                        amount=tax["amount"],
                    )
            SalesInvoicePayment.objects.create(
                invoice=invoice,
                payment_method_id=1,
                means_payment_id=_wompi_method_to_dian_means(order.selected_method_key),
                means_payment_name=f"Wompi ({order.selected_method_key or 'online'})",
                value_paid=computed["total"],
                reference=order.reference,
                position=0,
            )

    if created_new:
        write_audit_log(
            actor=actor,
            action="platform_subscription_invoice_created",
            entity="invoicing.SalesInvoice",
            entity_id=None,
            status=AuditLog.STATUS_SUCCESS,
            message=f"Factura propia NUVVI creada en borrador para orden Wompi {order.reference}.",
            metadata={
                "invoice_id": str(invoice.id),
                "order_reference": order.reference,
                "total": str(invoice.total),
                "charge_iva": charge_iva,
            },
        )

    if auto_emit:
        invoice = _auto_emit_platform_invoice(
            invoice,
            platform_company=company,
            customer_snapshot=customer_snapshot,
            email=email,
            reference=order.reference,
            actor=actor,
            document_number=document_number,
        )
    return invoice


def create_subscription_invoice_for_payment(
    payment,
    *,
    auto_emit: bool = True,
    actor=None,
    environment: str | None = None,
) -> SalesInvoice | None:
    """Crea la factura electrónica de NUVVI para un pago confirmado de suscripción (manual, renovación o recarga).

    Respeta estrictamente:
    - Si ``subscription.requires_electronic_invoice`` es ``False``, omite creación/envío y registra historial.
    - Deduplica contra pagos Wompi ya facturados mediante ``checkout_order_reference``.
    - Es idempotente por ``subscription_payment_id``.
    - Respeta fail-closed de MATIAS/DIAN y régimen tributario del emisor.
    """
    from apps.subscriptions.models import SubscriptionHistory, SubscriptionPayment

    subscription = payment.subscription
    reference = (payment.provider_reference or f"SUB-{subscription.pk}-PAY-{payment.pk}").strip()

    if not subscription.requires_electronic_invoice:
        _log_subscription_invoice_skipped(
            subscription=subscription,
            reference=reference,
            payment_id=payment.pk,
            actor=actor,
            source=payment.provider or payment.payment_method or "subscription_payment",
        )
        return None

    if payment.status != SubscriptionPayment.Status.CONFIRMED:
        return None

    amount_cop = Decimal(str(payment.amount or "0.00")).quantize(Decimal("0.01"))
    if amount_cop <= 0:
        return None

    tenant = subscription.tenant
    customer_company = (
        Company.objects.filter(tenant=tenant, is_platform_issuer=False, archived_at__isnull=True)
        .order_by("created_at")
        .first()
        if tenant is not None
        else None
    )
    resolved_env = resolve_platform_environment(
        environment or (customer_company.environment if customer_company else None)
    )
    platform_company, _ = get_or_init_platform_issuer(resolved_env, actor=actor)

    existing = SalesInvoice.objects.filter(
        company=platform_company,
        customer_snapshot__subscription_payment_id=payment.pk,
    ).first()
    if existing:
        return existing

    if payment.provider == "wompi" and payment.provider_reference:
        existing_wompi = SalesInvoice.objects.filter(
            company=platform_company,
            customer_snapshot__checkout_order_reference=payment.provider_reference,
        ).first()
        if existing_wompi:
            return existing_wompi

    if customer_company is not None:
        raw_dni = customer_company.nit or (tenant.nit if tenant else "")
        legal_name = (customer_company.legal_name or (tenant.name if tenant else "Cliente Nuvvi")).strip()[:255]
        email = (customer_company.email or (tenant.email if tenant else "")).strip().lower()
        doc_type = (customer_company.identity_document_code or "NIT").upper()
        doc_id = customer_company.identity_document_id or ""
        dv = customer_company.verification_digit or ""
        org_type_id = (
            1
            if "jur" in (customer_company.organization_type_name or "").lower()
            or (customer_company.organization_type_code or "") == "1"
            else 2
        )
        tax_regime_id = customer_company.accounting_regime_id or "2"
        tax_level_id = customer_company.fiscal_regime_id or "5"
        country_id = customer_company.country_id or "45"
        department_id = customer_company.department_id or ""
        city_id = customer_company.city_id or ""
        address = (customer_company.address or "").strip()[:255]
        mobile = (customer_company.mobile or customer_company.phone or (tenant.phone if tenant else "")).strip()
    else:
        raw_dni = tenant.nit if tenant else ""
        legal_name = (tenant.name if tenant else "Cliente Nuvvi").strip()[:255]
        email = (tenant.email if tenant else "").strip().lower()
        doc_type = "NIT"
        doc_id = ""
        dv = ""
        org_type_id = 1
        tax_regime_id = "2"
        tax_level_id = "5"
        country_id = "45"
        department_id = ""
        city_id = ""
        address = ""
        mobile = (tenant.phone if tenant else "").strip()

    doc_num = "".join(ch for ch in str(raw_dni or "") if ch.isdigit())
    charge_iva = is_platform_issuer_iva_responsible(platform_company)
    taxes = (
        [{"tax_id": "1", "code": "01", "name": "IVA", "rate": Decimal("19.00"), "fixed_amount": Decimal("0")}]
        if charge_iva
        else []
    )
    cycle_labels = {
        "monthly": "Mensual",
        "quarterly": "Trimestral",
        "semiannual": "Semestral",
        "yearly": "Anual",
    }
    cycle_label = cycle_labels.get(subscription.billing_cycle, subscription.billing_cycle)
    kind_labels = {
        "initial": "Suscripción",
        "renewal": "Renovación",
        "partial": "Pago parcial / Recarga",
    }
    kind_label = kind_labels.get(payment.payment_kind, "Suscripción")
    plan_label = (
        payment.plan_name_snapshot
        or (subscription.plan_snapshot or {}).get("name")
        or (subscription.plan.name if subscription.plan_id else "Plan NUVVI")
    )
    service_name = f"{kind_label} {plan_label} ({cycle_label})"
    service_desc = (
        f"Servicio SaaS NUVVI · {kind_label} · {plan_label} · Ciclo {cycle_label} · "
        f"Suscripción #{subscription.pk} · Pago #{payment.pk}"
    )

    line_input = {
        "quantity": Decimal("1.00"),
        "unit_price": amount_cop,
        "price_includes_tax": charge_iva,
        "taxes": taxes,
        "discount_type": "",
        "discount_value": Decimal("0"),
        "tax_behavior": "taxed" if charge_iva else "excluded",
    }
    computed = compute_document([line_input], {})
    calc_line = computed["lines"][0]

    customer_snapshot = {
        "company_name": legal_name,
        "dni": doc_num,
        "email": email,
        "identity_document_id": doc_id,
        "identity_document_code": doc_type,
        "verification_digit": dv,
        "type_organization_id": org_type_id,
        "tax_regime_id": tax_regime_id,
        "tax_level_id": tax_level_id,
        "country_id": country_id,
        "department_id": department_id,
        "city_id": city_id,
        "address": address,
        "mobile": mobile,
        "skip_inventory_deduction": True,
        "source": "subscription_payment",
        "subscription_id": subscription.pk,
        "subscription_payment_id": payment.pk,
        "payment_kind": payment.payment_kind,
        "provider": payment.provider or "manual",
        "provider_reference": reference,
        "requires_electronic_invoice": True,
    }

    with transaction.atomic():
        invoice = SalesInvoice.objects.create(
            company=platform_company,
            customer=None,
            customer_name=legal_name,
            customer_dni=doc_num,
            customer_snapshot=customer_snapshot,
            environment=platform_company.environment,
            status=SalesInvoice.STATUS_DRAFT,
            notes=f"Factura generada automáticamente por pago #{payment.pk} de suscripción #{subscription.pk}.",
            payment_terms=SalesInvoice.PAYMENT_CASH,
            subtotal_gross=computed["subtotal_gross"],
            line_discount_total=computed["line_discount_total"],
            global_discount_total=computed["global_discount_total"],
            subtotal_net=computed["subtotal_net"],
            tax_total=computed["tax_total"],
            total=computed["total"],
            currency=payment.currency or subscription.currency or "COP",
            client_uuid=uuid.uuid4(),
            quota_state="platform_unlimited",
            inventory_state="skipped",
            created_by=actor,
            version=1,
        )
        line = SalesInvoiceLine.objects.create(
            invoice=invoice,
            product=None,
            variant=None,
            product_name=service_name[:200],
            variant_sku="SAAS-NUVVI",
            variant_label="",
            description=service_desc[:500],
            unit_code="94",
            unit_name="Unidad",
            tax_behavior="taxed" if charge_iva else "excluded",
            quantity=Decimal("1.00"),
            unit_price=amount_cop,
            net_unit_price=calc_line["net_unit_price"],
            price_includes_tax=charge_iva,
            gross_amount=calc_line["gross_amount"],
            discount_percent=Decimal("0"),
            discount_amount=calc_line["discount_amount"],
            global_discount_amount=calc_line["global_discount_amount"],
            net_amount=calc_line["net_amount"],
            tax_amount=calc_line["tax_amount"],
            total=calc_line["total"],
            position=0,
        )
        for tax in calc_line["taxes"]:
            SalesInvoiceLineTax.objects.create(
                line=line,
                tax_id=tax["tax_id"],
                code=tax["code"],
                name=tax["name"],
                rate=tax["rate"],
                kind=tax["kind"],
                taxable_base=tax["taxable_base"],
                amount=tax["amount"],
            )
        SalesInvoicePayment.objects.create(
            invoice=invoice,
            payment_method_id=1,
            means_payment_id=_payment_method_to_dian_means(payment.payment_method or payment.provider),
            means_payment_name=(payment.payment_method or payment.provider or "Pago confirmado")[:100],
            value_paid=computed["total"],
            reference=reference[:120],
            position=0,
        )

    write_audit_log(
        actor=actor,
        tenant=tenant,
        action="platform_subscription_invoice_created",
        entity="invoicing.SalesInvoice",
        entity_id=None,
        status=AuditLog.STATUS_SUCCESS,
        message=f"Factura propia NUVVI creada en borrador para suscripción #{subscription.pk} (pago #{payment.pk}).",
        metadata={
            "invoice_id": str(invoice.id),
            "subscription_id": subscription.pk,
            "payment_id": payment.pk,
            "total": str(invoice.total),
            "charge_iva": charge_iva,
        },
    )
    SubscriptionHistory.objects.create(
        subscription=subscription,
        actor=actor,
        action="electronic_invoice_created",
        from_status=subscription.status,
        to_status=subscription.status,
        details={
            "payment_id": payment.pk,
            "invoice_id": str(invoice.id),
            "total": str(invoice.total),
            "reference": reference,
        },
    )

    if auto_emit:
        invoice = _auto_emit_platform_invoice(
            invoice,
            platform_company=platform_company,
            customer_snapshot=customer_snapshot,
            email=email,
            reference=reference,
            actor=actor,
        )
    return invoice
