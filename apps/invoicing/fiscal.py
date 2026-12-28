"""Preparación fiscal de facturas: resoluciones, validaciones y payload MATIAS.

No transmite documentos, no consume numeración y no descuenta existencias.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal
from urllib.parse import urlencode

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.audit.services import write_audit_log
from apps.billing.models import DigitalCertificateRecord, SubscriptionModuleBalance
from apps.companies.models import Company, CompanyProviderLink
from apps.inventory.models import StockBalance

from .models import InvoiceFiscalPreparation, NumberingRangeSnapshot, SalesInvoice
from .money import MoneyError, compute_document
from .serializers import build_stored_matias_money

DOCUMENT_TYPE_INVOICE = 7
OPERATION_STANDARD = 1
RESOLUTION_TYPES = {7}
TOLERANCE = Decimal("0.011")


class FiscalError(ValueError):
    def __init__(self, message, *, code="fiscal_error", status_code=400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _connection_context(company):
    from apps.dian.matias_service import decrypt_secret, get_connection, is_token_expired

    connection = get_connection(company.environment)
    if not connection.enabled or not connection.base_url or not connection.encrypted_access_token or is_token_expired(connection):
        raise FiscalError("La conexión MATIAS no está activa o el token venció.", code="matias_not_configured")
    if getattr(company, "is_platform_issuer", False):
        return connection, None, decrypt_secret(connection.encrypted_access_token)
    link = CompanyProviderLink.objects.filter(
        company=company,
        provider=CompanyProviderLink.PROVIDER_MATIAS,
        environment=company.environment,
    ).exclude(matias_client_uuid="").first()
    if not link:
        raise FiscalError("La empresa no tiene vínculo MATIAS con client_uuid.", code="matias_link_missing")
    return connection, link, decrypt_secret(connection.encrypted_access_token)


def _normalize_resolution(item):
    def number(value, default=0):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    return {
        "id": str(item.get("id") or ""),
        "type_document_id": number(item.get("type_document_id")),
        "resolution_number": str(item.get("resolution_number") or ""),
        "prefix": str(item.get("prefix") or ""),
        "invoice_name": str(item.get("invoice_name") or ""),
        "range_from": number(item.get("range_from")),
        "range_up": number(item.get("range_up")),
        "initial_number": number(item.get("initial_number")),
        "date_from": str(item.get("date_from") or ""),
        "date_up": str(item.get("date_up") or ""),
        "active": bool(number(item.get("active"), 0)),
    }


def _normalize_ranges(payload):
    try:
        body = payload["ResponseDian"]["Envelope"]["Body"]["GetNumberingRangeResponse"]["GetNumberingRangeResult"]
    except (KeyError, TypeError):
        return []
    raw = ((body.get("ResponseList") or {}).get("NumberRangeResponse") or [])
    if isinstance(raw, dict):
        raw = [raw]
    ranges = []
    for item in raw:
        ranges.append(
            {
                "resolution_number": str(item.get("ResolutionNumber") or ""),
                "resolution_date": str(item.get("ResolutionDate") or ""),
                "prefix": str(item.get("Prefix") or ""),
                "from_number": str(item.get("FromNumber") or ""),
                "to_number": str(item.get("ToNumber") or ""),
                "valid_from": str(item.get("ValidDateFrom") or ""),
                "valid_to": str(item.get("ValidDateTo") or ""),
                "technical_key": str(item.get("TechnicalKey") or ""),
            }
        )
    return ranges


def fetch_resolutions(company, *, sync=False):
    """Consulta resoluciones y, opcionalmente, sincroniza rangos con la DIAN."""
    from apps.dian.matias_service import matias_request

    warnings = []
    source = "provider"
    resolutions = []
    ranges = []
    sync_info = None
    if company.environment == "production" and not sync:
        warnings.append("La sincronización con la DIAN es explícita; usa actualizar para refrescar rangos.")
    try:
        connection, link, token = _connection_context(company)
        params = {"active": 1, "limit": 100}
        if link and link.matias_client_uuid:
            params["client_uuid"] = link.matias_client_uuid
        query = urlencode(params)
        response = matias_request(connection, f"/resolutions?{query}", token=token, timeout=10)
        if response["ok"]:
            data = response.get("data") or {}
            records = ((data.get("dataRecords") or {}).get("data") or [])
            resolutions = [
                _normalize_resolution(item)
                for item in records
                if _normalize_resolution(item)["type_document_id"] in RESOLUTION_TYPES
            ]
            NumberingRangeSnapshot.objects.create(
                company=company,
                environment=company.environment,
                document_type=DOCUMENT_TYPE_INVOICE,
                kind=NumberingRangeSnapshot.KIND_RESOLUTIONS,
                payload={"resolutions": resolutions},
                success=True,
            )
            if any(item.get("active") for item in resolutions):
                if link is not None:
                    from apps.companies.services import refresh_company_onboarding_status

                    refresh_company_onboarding_status(company, link=link, has_resolutions=True)
                elif getattr(company, "is_platform_issuer", False):
                    first_active = next((item for item in resolutions if item.get("active")), None)
                    _evaluate_platform_issuer_readiness(company, active_resolution=first_active)
        else:
            source = "cache"
            warnings.append("No se pudieron consultar las resoluciones; se usa la última copia disponible.")
    except FiscalError as exc:
        source = "cache"
        warnings.append(str(exc))
    except Exception:
        source = "cache"
        warnings.append("No se pudieron consultar las resoluciones; se usa la última copia disponible.")

    if source == "cache":
        snapshot = NumberingRangeSnapshot.objects.filter(
            company=company,
            environment=company.environment,
            document_type=DOCUMENT_TYPE_INVOICE,
            kind=NumberingRangeSnapshot.KIND_RESOLUTIONS,
            success=True,
        ).first()
        if snapshot:
            resolutions = (snapshot.payload or {}).get("resolutions", [])

    if sync or not resolutions:
        try:
            connection, link, token = _connection_context(company)
            params = {"type_id": 1, "sync": 1 if sync else 0}
            if link and link.matias_client_uuid:
                params["client_uuid"] = link.matias_client_uuid
            query = urlencode(params)
            response = matias_request(connection, f"/numbering-range?{query}", token=token, timeout=15)
            if response["ok"]:
                ranges = _normalize_ranges(response.get("data") or {})
                sync_info = (response.get("data") or {}).get("sync")
                NumberingRangeSnapshot.objects.create(
                    company=company,
                    environment=company.environment,
                    document_type=DOCUMENT_TYPE_INVOICE,
                    kind=NumberingRangeSnapshot.KIND_DIAN_RANGES,
                    payload={"ranges": ranges, "sync": sync_info},
                    success=True,
                )
            else:
                warnings.append("MATIAS no pudo consultar los rangos de numeración.")
        except Exception:
            warnings.append("Los rangos DIAN no pudieron verificarse en este momento.")

    return {
        "resolutions": resolutions,
        "ranges": ranges,
        "sync": sync_info,
        "source": source,
        "warnings": warnings,
        "environment": company.environment,
        "document_type": DOCUMENT_TYPE_INVOICE,
    }


def _check(checks, key, label, status, detail=""):
    checks.append({"key": key, "label": label, "status": status, "detail": detail})


def _is_consumer_final(invoice):
    snapshot = invoice.customer_snapshot or {}
    return bool(snapshot.get("consumer_final")) or (
        str(invoice.customer_dni) == "222222222222" and str(invoice.customer_name).strip().lower() == "consumidor final"
    )


def _certificate_status(company):
    certificate = DigitalCertificateRecord.objects.filter(
        tenant_id=company.tenant_id, nit_snapshot=company.nit, is_current=True
    ).first()
    if not certificate:
        return ("warning" if company.environment != "production" else "error", "No hay certificado registrado localmente.")
    if not certificate.is_valid_for_transmission:
        return "error", "El certificado registrado no está vigente."
    return "ok", f"Certificado vigente hasta {certificate.expires_at:%Y-%m-%d}." if certificate.expires_at else "Certificado vigente."


def _evaluate_platform_issuer_readiness(company, *, active_resolution=None, connection_ok=None, cert_status=None):
    """Evalúa requisitos fiscales reales del emisor principal (Casa de Software sin client_uuid).

    - No exige CompanyProviderLink porque factura desde la cuenta principal de MATIAS.
    - Sí exige: empresa activa, conexión/token MATIAS vigentes, resolución activa y
      (en producción) certificado digital válido.
    - Si cumple todos los requisitos reales, actualiza onboarding_status a READY_TO_INVOICE.
    """
    issues: list[str] = []
    if company.local_status != Company.LOCAL_ACTIVE or company.archived_at:
        issues.append("La empresa emisora principal está inactiva o archivada.")

    if connection_ok is None:
        try:
            _connection_context(company)
            connection_ok = True
        except FiscalError as exc:
            connection_ok = False
            issues.append(str(exc))
    elif not connection_ok:
        issues.append("La conexión MATIAS principal no está activa o el token venció.")

    if cert_status is None:
        cert_status, cert_detail = _certificate_status(company)
    else:
        cert_detail = ""
    if cert_status == "error":
        issues.append(cert_detail or "El certificado digital no está vigente para producción.")

    if not active_resolution or not active_resolution.get("resolution_number"):
        issues.append("No hay una resolución FEV activa para el emisor principal.")

    ready = not issues
    if ready and company.onboarding_status != Company.ONBOARDING_READY_TO_INVOICE:
        company.onboarding_status = Company.ONBOARDING_READY_TO_INVOICE
        company.save(update_fields=["onboarding_status", "updated_at"])
    return ready, issues


def _extract_doc_int(raw_value, *, prefix: str = "") -> int:
    text = str(raw_value or "").strip()
    if not text:
        return 0
    clean_prefix = str(prefix or "").strip()
    if clean_prefix and text.upper().startswith(clean_prefix.upper()):
        text = text[len(clean_prefix):].strip()
    return int(text) if text.isdigit() else 0


def _parse_remote_documents_list(data: dict) -> tuple[list[dict], int]:
    """Extrae registros y last_page de GET /documents en MATIAS."""
    if not isinstance(data, dict):
        return [], 1
    data_records = data.get("dataRecords")
    if isinstance(data_records, dict):
        rows = data_records.get("data")
        if isinstance(rows, list):
            try:
                last_page = int(data_records.get("last_page") or 1)
            except (TypeError, ValueError):
                last_page = 1
            return [r for r in rows if isinstance(r, dict)], max(1, last_page)
        if data_records:
            return [data_records], 1
    if isinstance(data_records, list):
        return [r for r in data_records if isinstance(r, dict)], 1
    raw_data = data.get("data")
    if isinstance(raw_data, list):
        return [r for r in raw_data if isinstance(r, dict)], 1
    if isinstance(raw_data, dict):
        if isinstance(raw_data.get("data"), list):
            try:
                last_page = int(raw_data.get("last_page") or 1)
            except (TypeError, ValueError):
                last_page = 1
            return [r for r in raw_data["data"] if isinstance(r, dict)], max(1, last_page)
    return [], 1


def resolve_next_free_document_number(
    company,
    resolution: dict,
    *,
    exclude_invoice_id=None,
) -> dict:
    """Determina el próximo consecutivo libre sin reutilizar ni tocar documentos ya validados.

    Cruza:
    1) range_from / initial_number de la resolución
    2) Máximo local en SalesInvoice / InvoiceFiscalPreparation transmitidas
    3) Máximo remoto real en MATIAS (GET /documents)

    Fail-closed: si GET /documents falla, retorna ok=False para evitar colisiones silenciosas.
    """
    from apps.dian.matias_service import matias_request, response_success

    prefix = str(resolution.get("prefix") or "").strip()
    resolution_number = str(resolution.get("resolution_number") or "").strip()
    range_from = int(resolution.get("range_from") or 1)
    range_up = int(resolution.get("range_up") or 0)
    initial_number = int(resolution.get("initial_number") or 0)
    base_start = max(range_from, initial_number, 1)

    # 1. Máximo local real
    max_local = 0
    local_qs = SalesInvoice.objects.filter(company=company, environment=company.environment)
    if exclude_invoice_id is not None:
        local_qs = local_qs.exclude(pk=exclude_invoice_id)
    for inv_prefix, inv_number, inv_fiscal in local_qs.values_list("prefix", "number", "fiscal_number"):
        clean_inv_prefix = str(inv_prefix or "").strip()
        if prefix and clean_inv_prefix and clean_inv_prefix.upper() != prefix.upper():
            continue
        for candidate in (inv_fiscal, inv_number):
            text = str(candidate or "").strip()
            if not text:
                continue
            if prefix and not text.isdigit() and not text.upper().startswith(prefix.upper()):
                continue
            num = _extract_doc_int(text, prefix=prefix)
            if num > max_local:
                max_local = num

    prep_qs = InvoiceFiscalPreparation.objects.filter(
        company=company,
        environment=company.environment,
        invoice__status__in=(
            SalesInvoice.STATUS_VALIDATED,
            SalesInvoice.STATUS_SENDING,
            SalesInvoice.STATUS_UNCERTAIN,
            SalesInvoice.STATUS_PREPARED,
        ),
    )
    if exclude_invoice_id is not None:
        prep_qs = prep_qs.exclude(invoice_id=exclude_invoice_id)
    if resolution_number:
        prep_qs = prep_qs.filter(resolution_number=resolution_number)
    for prep_prefix, prep_payload in prep_qs.values_list("prefix", "payload"):
        clean_prep_prefix = str(prep_prefix or "").strip()
        if prefix and clean_prep_prefix and clean_prep_prefix.upper() != prefix.upper():
            continue
        if isinstance(prep_payload, dict) and prep_payload.get("document_number") is not None:
            num = _extract_doc_int(prep_payload.get("document_number"), prefix=prefix)
            if num > max_local:
                max_local = num

    # 2. Máximo remoto real en MATIAS (GET /documents)
    max_remote = 0
    try:
        connection, link, token = _connection_context(company)
    except FiscalError as exc:
        return {"ok": False, "reason": "connection_unavailable", "error": str(exc)}

    for page in range(1, 21):
        params: dict[str, object] = {"page": page, "limit": 100}
        if prefix:
            params["prefix"] = prefix
        if resolution_number:
            params["resolution_number"] = resolution_number
        if link and link.matias_client_uuid:
            params["client_uuid"] = link.matias_client_uuid
        response = matias_request(connection, f"/documents?{urlencode(params)}", token=token, timeout=15)
        if not response.get("ok") or not response_success(response.get("data")):
            return {
                "ok": False,
                "reason": "remote_lookup_failed",
                "error": str(response.get("error") or "No se pudo consultar el listado de documentos en MATIAS."),
            }
        rows, last_page = _parse_remote_documents_list(response.get("data") or {})
        for row in rows:
            row_prefix = str(row.get("prefix") or "").strip()
            row_res = str(row.get("resolution_number") or "").strip()
            if resolution_number and row_res and row_res != resolution_number:
                continue
            if prefix and row_prefix and row_prefix.upper() != prefix.upper():
                continue
            for key in ("document_number", "consecutive", "number", "fiscal_number", "document_number_full"):
                val = row.get(key)
                if val in (None, ""):
                    continue
                text = str(val).strip()
                if prefix and not text.isdigit() and not text.upper().startswith(prefix.upper()):
                    continue
                num = _extract_doc_int(text, prefix=prefix)
                if num > max_remote:
                    max_remote = num
        if page >= last_page or not rows:
            break

    candidate = max(base_start, max_local + 1, max_remote + 1)
    for _ in range(100):
        if range_up and candidate > range_up:
            return {
                "ok": False,
                "reason": "range_exhausted",
                "error": f"No hay consecutivos disponibles dentro del rango autorizado ({range_from}–{range_up}).",
            }
        if not has_local_invoice_number_collision(
            company,
            environment=company.environment,
            prefix=prefix,
            document_number=candidate,
            resolution_number=resolution_number,
            exclude_invoice_id=exclude_invoice_id,
        ):
            return {
                "ok": True,
                "document_number": candidate,
                "prefix": prefix,
                "resolution_number": resolution_number,
                "max_local": max_local,
                "max_remote": max_remote,
            }
        candidate += 1

    return {
        "ok": False,
        "reason": "collision_loop_exceeded",
        "error": "No se encontró un consecutivo libre tras revisar 100 posiciones.",
    }


def has_local_invoice_number_collision(
    company,
    *,
    environment: str,
    prefix: str,
    document_number: int,
    resolution_number: str = "",
    exclude_invoice_id=None,
) -> bool:
    """Verifica colisión local usando los campos reales de SalesInvoice (number, prefix, fiscal_number)."""
    from django.db.models import Q

    num_str = str(int(document_number))
    clean_prefix = str(prefix or "").strip()
    full_number = f"{clean_prefix}{num_str}"
    number_q = Q(fiscal_number=full_number) | Q(number=full_number)
    if clean_prefix:
        number_q |= Q(prefix=clean_prefix, number=num_str)
    else:
        number_q |= Q(prefix__in=("", None), number=num_str)
    qs = SalesInvoice.objects.filter(company=company, environment=environment).filter(number_q)
    if resolution_number:
        qs = qs.filter(preparations__resolution_number=resolution_number)
    if exclude_invoice_id is not None:
        qs = qs.exclude(pk=exclude_invoice_id)
    return qs.distinct().exists()


def _quota_status(company):
    if getattr(company, "is_platform_issuer", False):
        return "ok", "Cuenta principal Casa de Software: sin límite local (consume bolsa global MATIAS)."
    now = timezone.now()
    balance = SubscriptionModuleBalance.objects.filter(
        company=company,
        tenant_id=company.tenant_id,
        module=SubscriptionModuleBalance.Module.INVOICING,
        status=SubscriptionModuleBalance.Status.ACTIVE,
        period_starts_at__lte=now,
        period_ends_at__gt=now,
    ).order_by("period_ends_at").first()
    if not balance and company.tenant_id:
        from apps.subscriptions.matias_quota_service import ensure_invoicing_module_balance
        from apps.subscriptions.models import Subscription

        active_sub = (
            Subscription.objects.filter(
                tenant_id=company.tenant_id,
                status__in=(Subscription.Status.ACTIVE, Subscription.Status.TRIALING),
                current_period_start__lte=now,
                current_period_end__gt=now,
            )
            .order_by("-current_period_end", "-id")
            .first()
        )
        if active_sub:
            ensure_invoicing_module_balance(active_sub, company=company)
            balance = SubscriptionModuleBalance.objects.filter(
                company=company,
                tenant_id=company.tenant_id,
                module=SubscriptionModuleBalance.Module.INVOICING,
                status=SubscriptionModuleBalance.Status.ACTIVE,
                period_starts_at__lte=now,
                period_ends_at__gt=now,
            ).order_by("period_ends_at").first()
    if not balance:
        return ("warning" if company.environment != "production" else "error", "No hay cupo de facturación vigente.")
    if balance.remaining_documents - balance.committed_documents < 1:
        return "error", "El cupo de documentos está agotado."
    return "ok", f"Documentos disponibles: {balance.remaining_documents}."


def _resolution_from_snapshot(company, resolution_id):
    snapshot = NumberingRangeSnapshot.objects.filter(
        company=company,
        environment=company.environment,
        document_type=DOCUMENT_TYPE_INVOICE,
        kind=NumberingRangeSnapshot.KIND_RESOLUTIONS,
        success=True,
    ).first()
    if not snapshot:
        return None
    for item in (snapshot.payload or {}).get("resolutions", []):
        if str(item.get("id")) == str(resolution_id) or item.get("resolution_number") == str(resolution_id):
            return item
    return None


def _parse_date(value):
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def validate_resolution(company, resolution_id):
    resolution = _resolution_from_snapshot(company, resolution_id)
    if not resolution:
        return None, "Selecciona una resolución vigente de esta empresa."
    if resolution.get("type_document_id") != DOCUMENT_TYPE_INVOICE:
        return resolution, "La resolución no corresponde a factura electrónica de venta."
    if not resolution.get("active"):
        return resolution, "La resolución está inactiva."
    today = timezone.localdate()
    start = _parse_date(resolution.get("date_from"))
    end = _parse_date(resolution.get("date_up"))
    if start and today < start:
        return resolution, "La resolución aún no está vigente."
    if end and today > end:
        return resolution, "La resolución está vencida."
    if resolution.get("range_up") and resolution.get("initial_number", 0) > resolution["range_up"]:
        return resolution, "El rango autorizado está agotado."
    if not resolution.get("resolution_number"):
        return resolution, "La resolución no tiene número."
    return resolution, ""


def _validate_totals(invoice):
    inputs = []
    for line in invoice.lines.all():
        taxes = [
            {
                "tax_id": tax.tax_id,
                "code": tax.code,
                "name": tax.name,
                "rate": tax.rate,
                "fixed_amount": (tax.amount / line.quantity) if tax.kind == "fixed" and line.quantity else Decimal("0"),
            }
            for tax in line.taxes.all()
        ]
        discount_type = "percent" if line.discount_percent > 0 else "amount" if line.discount_amount > 0 else ""
        inputs.append(
            {
                "quantity": line.quantity,
                "unit_price": line.unit_price,
                "price_includes_tax": line.price_includes_tax,
                "taxes": taxes,
                "discount_type": discount_type,
                "discount_value": line.discount_percent if discount_type == "percent" else line.discount_amount,
                "tax_behavior": line.tax_behavior,
            }
        )
    result = compute_document(
        inputs,
        {
            "type": invoice.global_discount_type,
            "value": invoice.global_discount_value,
        },
    )
    stored = (invoice.subtotal_net, invoice.tax_total, invoice.total)
    computed = (result["subtotal_net"], result["tax_total"], result["total"])
    return all(abs(a - b) <= TOLERANCE for a, b in zip(stored, computed)), result


def _stock_check(invoice):
    if not invoice.location_id:
        return []
    requested = {}
    for line in invoice.lines.all():
        if line.variant_id:
            requested[line.variant_id] = requested.get(line.variant_id, Decimal("0")) + line.quantity
    balances = {
        row["variant_id"]: row["total"]
        for row in StockBalance.objects.filter(
            company=invoice.company, location=invoice.location, variant_id__in=requested.keys()
        )
        .values("variant_id")
        .annotate(total=Sum("quantity"))
    }
    problems = []
    for variant_id, quantity in requested.items():
        available = balances.get(variant_id, Decimal("0"))
        if quantity > available:
            problems.append(f"Stock insuficiente en la variante {variant_id}: disponible {available}.")
    return problems


def _build_customer(invoice):
    snapshot = invoice.customer_snapshot or {}
    raw_mobile_digits = "".join(ch for ch in str(snapshot.get("mobile") or "") if ch.isdigit())
    if raw_mobile_digits.startswith("57") and len(raw_mobile_digits) == 12:
        raw_mobile_digits = raw_mobile_digits[2:]
    clean_mobile = raw_mobile_digits if 7 <= len(raw_mobile_digits) <= 15 else ""
    customer = {
        "company_name": invoice.customer_name,
        "dni": invoice.customer_dni,
        "email": snapshot.get("email", ""),
        "identity_document_id": str(snapshot.get("identity_document_id") or ""),
        "type_organization_id": snapshot.get("type_organization_id") or 2,
        "tax_regime_id": snapshot.get("tax_regime_id") or "2",
        "tax_level_id": str(snapshot.get("tax_level_id") or "5"),
        "country_id": str(snapshot.get("country_id") or "45"),
        "city_id": str(snapshot.get("city_id") or ""),
        "address": snapshot.get("address", ""),
        "postal_code": snapshot.get("postal_code") or "000000",
        "mobile": clean_mobile,
    }
    return {key: value for key, value in customer.items() if value not in (None, "")}


def build_payload(
    invoice,
    resolution,
    *,
    document_uuid,
    graphic_representation=True,
    send_email=False,
    document_number=None,
):
    matias_money = build_stored_matias_money(invoice)
    payments = [
        {
            "payment_method_id": payment.payment_method_id,
            "means_payment_id": payment.means_payment_id,
            "value_paid": f"{payment.value_paid:.2f}",
            **({"payment_due_date": payment.due_date.isoformat()} if payment.due_date else {}),
            **({"duration_measure": str(payment.duration_days)} if payment.duration_days else {}),
        }
        for payment in invoice.payments.all()
    ]
    if not payments:
        payments = [
            {
                "payment_method_id": 1,
                "means_payment_id": 10,
                "value_paid": f"{invoice.total:.2f}",
            }
        ]
    from django.conf import settings

    own_pdf = bool(getattr(settings, "NUVVI_PDF_ENGINE_ENABLED", True))
    snap = invoice.customer_snapshot or {}
    is_type_03 = snap.get("contingency_type") == "03"
    payload = {
        "uuid": str(document_uuid),
        "resolution_number": resolution["resolution_number"],
        "type_document_id": 9 if is_type_03 else DOCUMENT_TYPE_INVOICE,
        "operation_type_id": OPERATION_STANDARD,
        "lines": matias_money["lines"],
        "payments": payments,
        "legal_monetary_totals": matias_money["legal_monetary_totals"],
        "tax_totals": matias_money["tax_totals"],
        # Cuando NUVVI genera su propio PDF y envía sus correos, MATIAS opera solo como motor fiscal.
        "graphic_representation": 0 if own_pdf else (1 if graphic_representation else 0),
        "send_email": 0,
    }
    if is_type_03 and snap.get("contingency_number"):
        payload["additional_document_reference"] = {
            "id": f"{snap.get('contingency_prefix') or ''}{snap.get('contingency_number')}",
            "issue_date": str(snap.get("original_issued_at") or "")[:10] or timezone.now().date().isoformat(),
            "document_type_code": "03",
        }
    if resolution.get("prefix"):
        payload["prefix"] = resolution["prefix"]
    if document_number is not None:
        payload["document_number"] = int(document_number)
    if not _is_consumer_final(invoice):
        payload["customer"] = _build_customer(invoice)
    if invoice.notes:
        payload["notes"] = invoice.notes
    return payload


def prepare_invoice(
    invoice,
    *,
    resolution_id,
    graphic_representation=True,
    send_email=False,
    user=None,
    request=None,
    document_number=None,
):
    if invoice.status not in (SalesInvoice.STATUS_DRAFT, SalesInvoice.STATUS_REJECTED):
        raise FiscalError("Solo se preparan borradores o facturas rechazadas.", code="not_draft")
    company = invoice.company
    invoice = (
        SalesInvoice.objects.select_related("company", "warehouse", "location")
        .prefetch_related("lines__taxes", "payments")
        .get(pk=invoice.pk)
    )
    checks = []
    blocking = []
    warnings = []

    def fail(key, label, message):
        _check(checks, key, label, "error", message)
        blocking.append(message)

    def warn(key, label, message):
        _check(checks, key, label, "warning", message)
        warnings.append(message)

    # Empresa y ambiente
    if company.local_status == Company.LOCAL_ACTIVE and not company.archived_at:
        _check(checks, "company", "Empresa habilitada", "ok", company.legal_name)
    else:
        fail("company", "Empresa habilitada", "La empresa está inactiva o archivada.")
    is_platform = bool(getattr(company, "is_platform_issuer", False))
    if not is_platform:
        if company.onboarding_status == Company.ONBOARDING_READY_TO_INVOICE:
            _check(checks, "onboarding", "Alistamiento DIAN", "ok", "Empresa lista para facturar.")
        else:
            fail("onboarding", "Alistamiento DIAN", "La empresa no ha completado el alistamiento para facturar.")
    from .emission import emission_enabled_for

    if emission_enabled_for(company):
        _check(checks, "environment", "Ambiente", "ok", f"{company.environment}. Emisión habilitada en {company.environment}.")
    else:
        _check(checks, "environment", "Ambiente", "ok", f"{company.environment}. La emisión real está deshabilitada en esta fase.")

    # Conexión
    connection_ok = False
    try:
        _connection_context(company)
        connection_ok = True
        _check(checks, "connection", "Conexión MATIAS", "ok", "Conexión y token vigentes.")
    except FiscalError as exc:
        fail("connection", "Conexión MATIAS", str(exc))

    # Certificado
    cert_status, cert_detail = _certificate_status(company)
    if cert_status == "ok":
        _check(checks, "certificate", "Certificado digital", "ok", cert_detail)
    elif cert_status == "error":
        fail("certificate", "Certificado digital", cert_detail)
    else:
        warn("certificate", "Certificado digital", cert_detail)

    # Cupo
    quota_status, quota_detail = _quota_status(company)
    if quota_status == "ok":
        _check(checks, "quota", "Cupo de documentos", "ok", quota_detail)
    elif quota_status == "error":
        fail("quota", "Cupo de documentos", quota_detail)
    else:
        warn("quota", "Cupo de documentos", quota_detail)

    # Resolución
    resolution, resolution_error = validate_resolution(company, resolution_id)
    if resolution and not resolution_error:
        _check(
            checks,
            "resolution",
            "Resolución de numeración",
            "ok",
            f"{resolution['resolution_number']} · prefijo {resolution.get('prefix') or '(sin prefijo)'} · "
            f"{resolution.get('date_from')} a {resolution.get('date_up')}",
        )
    else:
        fail("resolution", "Resolución de numeración", resolution_error or "Resolución inválida.")

    if is_platform:
        platform_ready, platform_issues = _evaluate_platform_issuer_readiness(
            company,
            active_resolution=resolution if (resolution and not resolution_error) else None,
            connection_ok=connection_ok,
            cert_status=cert_status,
        )
        if platform_ready:
            _check(checks, "onboarding", "Alistamiento DIAN", "ok", "Emisor principal listo (cuenta Casa de Software MATIAS verificada).")
        else:
            fail(
                "onboarding",
                "Alistamiento DIAN",
                platform_issues[0] if platform_issues else "El emisor principal no cumple los requisitos fiscales.",
            )

    if document_number is not None:
        try:
            doc_num_int = int(document_number)
        except (TypeError, ValueError):
            doc_num_int = 0
        if doc_num_int <= 0:
            fail("document_number", "Consecutivo", "El consecutivo explícito debe ser un entero positivo.")
        elif resolution and not resolution_error:
            r_from = int(resolution.get("range_from") or 0)
            r_up = int(resolution.get("range_up") or 0)
            if (r_from and doc_num_int < r_from) or (r_up and doc_num_int > r_up):
                fail(
                    "document_number",
                    "Consecutivo",
                    f"El consecutivo {doc_num_int} está fuera del rango autorizado ({r_from}–{r_up}).",
                )
            else:
                if has_local_invoice_number_collision(
                    company,
                    environment=company.environment,
                    prefix=resolution.get("prefix") or "",
                    document_number=doc_num_int,
                    resolution_number=resolution["resolution_number"],
                    exclude_invoice_id=invoice.pk,
                ):
                    fail(
                        "document_number",
                        "Consecutivo",
                        f"El consecutivo {resolution.get('prefix') or ''}{doc_num_int} ya está asignado a otra factura local.",
                    )
                else:
                    _check(
                        checks,
                        "document_number",
                        "Consecutivo explícito",
                        "ok",
                        f"{resolution.get('prefix') or ''}{doc_num_int} (sin colisión local).",
                    )
        document_number = doc_num_int if doc_num_int > 0 else None

    # Cliente
    snapshot = invoice.customer_snapshot or {}
    from .platform_issuer import subscription_blocks_electronic_invoice

    blocked_by_sub, blocked_sub_id = subscription_blocks_electronic_invoice(invoice)
    if blocked_by_sub:
        fail(
            "subscription_electronic_invoice",
            "Facturación electrónica de suscripción",
            f"La suscripción #{blocked_sub_id} está configurada para no facturarse electrónicamente.",
        )
    if _is_consumer_final(invoice):
        _check(checks, "customer", "Adquiriente", "ok", "Consumidor final: se omite el objeto customer.")
    elif invoice.customer_name and invoice.customer_dni and snapshot.get("identity_document_id"):
        _check(checks, "customer", "Adquiriente", "ok", f"{invoice.customer_name} · {invoice.customer_dni}")
        if not snapshot.get("email"):
            warn("customer_email", "Correo del adquiriente", "El cliente no tiene correo registrado; no se enviará por email.")
        if str(snapshot.get("country_id") or "45") == "45" and not snapshot.get("city_id"):
            fail("customer_city", "Municipio del adquiriente", "Falta el municipio del adquiriente para Colombia.")
    else:
        fail("customer", "Adquiriente", "Faltan datos fiscales del adquiriente.")

    # Productos, unidades y totales
    lines = list(invoice.lines.all())
    if not lines:
        fail("lines", "Productos", "La factura no tiene productos.")
    else:
        missing_units = [line.product_name for line in lines if not line.unit_code]
        if missing_units:
            fail("units", "Unidades de medida", f"Productos sin unidad MATIAS: {', '.join(missing_units[:3])}.")
        else:
            _check(checks, "units", "Unidades de medida", "ok", f"{len(lines)} referencias con unidad fiscal.")
    try:
        totals_ok, recalculated = _validate_totals(invoice)
    except MoneyError as exc:
        totals_ok = False
        recalculated = None
        fail("totals_calc", "Totales", str(exc))
    if totals_ok:
        _check(checks, "totals", "Impuestos y descuentos", "ok", f"Total recalculado {recalculated['total']} COP.")
    elif recalculated is not None:
        fail("totals", "Impuestos y descuentos", "Los totales guardados no coinciden con el recálculo del backend.")
    if invoice.total <= 0:
        fail("total_positive", "Total", "El total debe ser mayor que cero.")

    # Consistencia tributaria: No responsable de IVA no debe cobrar IVA > 0
    is_non_iva = (
        str(company.accounting_regime_code or "").strip() == "49"
        or "no responsable de iva" in str(company.accounting_regime_name or "").lower()
    )
    has_positive_iva = any(
        (str(tax.tax_id) == "1" or str(tax.code) == "01") and Decimal(str(tax.amount or 0)) > 0
        for line in lines
        for tax in line.taxes.all()
    )
    if is_non_iva and has_positive_iva:
        msg = "La empresa figura como No responsable de IVA pero la factura incluye IVA."
        if company.environment == "production":
            fail("tax_regime_consistency", "Consistencia tributaria", msg)
        else:
            warn("tax_regime_consistency", "Consistencia tributaria", msg)

    # Existencias (no aplica al emisor propio sin inventario ni a facturas de servicio)
    if getattr(invoice.company, "is_platform_issuer", False) or (snapshot.get("skip_inventory_deduction")):
        _check(checks, "stock", "Existencias", "ok", "Facturación de servicios sin inventario.")
    else:
        stock_problems = _stock_check(invoice)
        if stock_problems:
            fail("stock", "Existencias", stock_problems[0])
        elif invoice.location_id:
            _check(checks, "stock", "Existencias", "ok", "Disponibilidad verificada por ubicación.")
        else:
            warn("stock", "Existencias", "La factura no tiene ubicación de salida; no se pudo verificar stock.")

    # Pagos
    payments = list(invoice.payments.all())
    if not payments:
        warn("payments", "Medios de pago", "Sin medios de pago registrados.")
    else:
        paid = sum((payment.value_paid for payment in payments), Decimal("0.00"))
        invalid_credit = [p for p in payments if p.payment_method_id == 2 and not p.due_date]
        if invalid_credit:
            fail("payments_credit", "Medios de pago", "Un pago a crédito no tiene fecha de vencimiento.")
        elif paid > invoice.total:
            fail("payments_total", "Medios de pago", "Los pagos superan el total de la factura.")
        else:
            _check(checks, "payments", "Medios de pago", "ok", f"Pagado {paid} de {invoice.total} COP.")

    # Gate de esquema: informativo, no bloquea preparación local.
    from django.conf import settings

    if getattr(settings, "MATIAS_SANDBOX_DOCUMENT_SCHEMA_VERIFIED", False):
        _check(checks, "schema", "Esquema MATIAS", "ok", "Esquema verificado por configuración.")
    else:
        warn("schema", "Esquema MATIAS", "El esquema UBL/endpoint no está verificado; la preparación es local. La emisión Sandbox requiere habilitación explícita y Producción permanece fail-closed.")

    if send_email and not (snapshot.get("email") or "").strip():
        warn("send_email", "Envío por correo", "No hay correo válido; se prepara sin envío.")
        send_email = False

    totals = {
        "subtotal_gross": str(invoice.subtotal_gross),
        "line_discount_total": str(invoice.line_discount_total),
        "global_discount_total": str(invoice.global_discount_total),
        "subtotal_net": str(invoice.subtotal_net),
        "tax_total": str(invoice.tax_total),
        "total": str(invoice.total),
        "currency": invoice.currency,
    }

    if blocking or not resolution:
        write_audit_log(
            request=request,
            actor=user,
            tenant=company.tenant,
            action="preparacion_fiscal_factura",
            entity="SalesInvoice",
            entity_id=None,
            status=AuditLog.STATUS_WARNING,
            message="Preparación fiscal bloqueada.",
            metadata={"invoice": str(invoice.pk), "version": invoice.version, "blocking": len(blocking)},
        )
        result = {
            "prepared": False,
            "checks": checks,
            "blocking": blocking,
            "warnings": warnings,
            "totals": totals,
            "resolution": resolution,
        }
        if quota_status == "error":
            from apps.billing.services import get_quota_snapshot

            result["quota_exhausted"] = True
            result["quota_info"] = get_quota_snapshot(company, document_type="Factura electrónica")
        return result

    document_uuid = invoice.document_uuid
    if not document_uuid:
        import uuid as uuid_module

        document_uuid = uuid_module.uuid4()
    payload = build_payload(
        invoice,
        resolution,
        document_uuid=document_uuid,
        graphic_representation=graphic_representation,
        send_email=send_email,
        document_number=document_number,
    )
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    payload_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    with transaction.atomic():
        from .models import InvoiceEmissionAttempt

        locked = SalesInvoice.objects.select_for_update().get(pk=invoice.pk)
        if locked.version != invoice.version:
            raise FiscalError("La factura cambió durante la preparación. Recarga e intenta de nuevo.", code="version_conflict", status_code=409)
        if locked.status not in (SalesInvoice.STATUS_DRAFT, SalesInvoice.STATUS_REJECTED):
            raise FiscalError("La factura ya no está en borrador o rechazada; no se puede re-preparar.", code="invalid_state", status_code=409)
        if locked.emission_attempts.filter(
            status__in=(InvoiceEmissionAttempt.STATUS_QUEUED, InvoiceEmissionAttempt.STATUS_SENDING)
        ).exists():
            raise FiscalError(
                "Hay un envío fiscal en curso para esta factura; espera a que finalice antes de re-preparar.",
                code="emission_in_progress",
                status_code=409,
            )
        locked.preparations.filter(status=InvoiceFiscalPreparation.STATUS_PREPARED).update(
            status=InvoiceFiscalPreparation.STATUS_INVALIDATED, invalidated_at=timezone.now()
        )
        if not locked.document_uuid:
            locked.document_uuid = document_uuid
            locked.save(update_fields=["document_uuid", "updated_at"])
        preparation = InvoiceFiscalPreparation.objects.create(
            invoice=locked,
            company=company,
            environment=company.environment,
            invoice_version=locked.version,
            document_uuid=document_uuid,
            resolution_id=str(resolution.get("id") or ""),
            resolution_number=resolution["resolution_number"],
            prefix=resolution.get("prefix") or "",
            payload_hash=payload_hash,
            payload=payload,
            checks=checks,
            blocking=[],
            warnings=warnings,
            totals=totals,
            graphic_representation=bool(graphic_representation),
            send_email=bool(send_email),
            created_by=user,
        )

    write_audit_log(
        request=request,
        actor=user,
        tenant=company.tenant,
        action="preparacion_fiscal_factura",
        entity="SalesInvoice",
        entity_id=None,
        status=AuditLog.STATUS_SUCCESS,
        message="Preparación fiscal generada.",
        metadata={
            "invoice": str(invoice.pk),
            "preparation": str(preparation.pk),
            "version": invoice.version,
            "resolution": resolution["resolution_number"],
            "hash": payload_hash[:16],
        },
    )
    return {
        "prepared": True,
        "preparation_id": str(preparation.pk),
        "document_uuid": str(document_uuid),
        "payload_hash": payload_hash,
        "invoice_version": invoice.version,
        "checks": checks,
        "blocking": [],
        "warnings": warnings,
        "totals": totals,
        "resolution": resolution,
        "payload": payload,
    }


def latest_preparation(invoice):
    return invoice.preparations.filter(status=InvoiceFiscalPreparation.STATUS_PREPARED).first()
