from __future__ import annotations

import hashlib
import hmac
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
import uuid
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from apps.companies.services import calculate_nit_verification_digit
from apps.dian.matias_service import decrypt_secret
from apps.leads.models import Lead, LeadActivity
from apps.plans.models import Plan, PlanBundle
from apps.plans.pricing import compute_online_certificate_fee

from .models import CheckoutOrder, WompiGatewayConfig
from .wompi_provisioning import provision_customer_account_for_order, resolve_account_holder
from .wompi_views import WOMPI_METHODS_CATALOG


class CheckoutThrottle(AnonRateThrottle):
    rate = "60/hour"


DIAN_DOCUMENT_TYPES = {"NIT", "CC", "CE", "PP", "TI", "DIE"}
DIAN_TAX_REGIMES = {
    "no_responsable_iva",
    "responsable_iva",
    "regimen_simple",
    "gran_contribuyente",
    "autorretenedor",
}

WOMPI_WEB_CHECKOUT_URL = "https://checkout.wompi.co/p/"
logger = logging.getLogger(__name__)


def _sanitize_payment_description(text: str) -> str:
    cleaned = str(text or "").replace("'", "").replace('"', "").strip()
    return (cleaned or "Suscripcion Nuvvi")[:64]


def _normalize_wompi_phone(raw_phone: str) -> str:
    digits = "".join(ch for ch in str(raw_phone or "") if ch.isdigit())
    if len(digits) == 10 and digits.startswith("3"):
        return f"+57{digits}"
    if len(digits) == 12 and digits.startswith("573"):
        return f"+{digits}"
    if 10 <= len(digits) <= 15:
        return f"+{digits}"
    return ""


def _extract_wompi_error(body: dict[str, Any]) -> tuple[str, str]:
    err = body.get("error") if isinstance(body.get("error"), dict) else {}
    err_type = str(err.get("type") or "").strip()
    reason = str(err.get("reason") or "").strip()
    messages = err.get("messages")
    parts: list[str] = []
    if reason:
        parts.append(reason)
    if isinstance(messages, dict):
        for field, val in messages.items():
            if isinstance(val, list):
                joined = ", ".join(str(x) for x in val if x)
                if joined:
                    parts.append(f"{field}: {joined}")
            elif val:
                parts.append(f"{field}: {val}")
    elif isinstance(messages, list):
        parts.extend(str(x) for x in messages if x)
    elif messages:
        parts.append(str(messages))
    if not parts and err_type:
        parts.append(err_type)
    return ("; ".join(parts) or "Wompi no pudo procesar la transacción."), err_type


def _wompi_api_base(env: str) -> str:
    return (
        "https://sandbox.wompi.co/v1"
        if env == WompiGatewayConfig.Environment.SANDBOX
        else "https://production.wompi.co/v1"
    )


def _safe_decrypt(encrypted: str) -> str:
    if not encrypted:
        return ""
    try:
        return decrypt_secret(encrypted) or ""
    except Exception:
        return ""


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    bearer_token: str = "",
    timeout: int = 12,
) -> tuple[int, dict[str, Any]]:
    headers = {"Accept": "application/json"}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"

    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            parsed = json.loads(raw) if raw else {}
        except Exception:
            parsed = {"error": {"reason": raw[:300]}}
        return exc.code, parsed
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, {"error": {"type": "NETWORK_ERROR", "reason": str(exc)[:300]}}


def _to_cents(value: Decimal | str | None) -> int:
    if value is None or value == "":
        return 0
    dec = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return int(dec * 100)


def compute_wompi_integrity_signature(
    reference: str,
    amount_in_cents: int,
    currency: str,
    integrity_secret: str,
) -> str:
    raw = f"{reference}{amount_in_cents}{currency}{integrity_secret}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def verify_wompi_event_checksum(payload: dict[str, Any], events_secret: str, header_checksum: str = "") -> bool:
    if not events_secret:
        return False
    signature = payload.get("signature") or {}
    expected_checksum = str(header_checksum or signature.get("checksum") or "").strip().lower()
    properties = signature.get("properties") or []
    timestamp = payload.get("timestamp")
    data = payload.get("data") or {}
    if not expected_checksum or not isinstance(properties, list) or timestamp is None:
        return False

    parts: list[str] = []
    for prop in properties:
        node: Any = data
        for segment in str(prop).split("."):
            if isinstance(node, dict):
                node = node.get(segment)
            else:
                node = None
                break
        if node is None:
            return False
        parts.append(str(node))

    parts.append(str(timestamp))
    parts.append(events_secret)
    computed = hashlib.sha256("".join(parts).encode("utf-8")).hexdigest().lower()
    return hmac.compare_digest(computed, expected_checksum)


def _fetch_merchant_acceptance(cfg: WompiGatewayConfig) -> dict[str, Any]:
    if not cfg.public_key:
        return {}
    cache_key = f"wompi_merchant_acceptance_{cfg.environment}_{cfg.public_key[:16]}"
    cached = cache.get(cache_key)
    if cached:
        return cached
    url = f"{_wompi_api_base(cfg.environment)}/merchants/{urllib.parse.quote(cfg.public_key)}"
    code, body = _http_json(url, method="GET", timeout=8)
    if code == 200:
        data = body.get("data") or {}
        result = {
            "merchant_name": str(data.get("name") or cfg.merchant_name or ""),
            "presigned_acceptance": data.get("presigned_acceptance") or {},
            "presigned_personal_data_auth": data.get("presigned_personal_data_auth") or {},
            "accepted_payment_methods": [str(x) for x in (data.get("accepted_payment_methods") or [])],
        }
        cache.set(cache_key, result, timeout=300)
        return result
    return {}


def _build_offer_pricing(
    *,
    kind: str,
    offer_id: int,
    name: str,
    billing_cycle: str,
    plan_price: Decimal | str | None,
    base_certificate_fee: Decimal | str | None,
    certificate_included_annual: bool,
) -> dict[str, Any] | None:
    plan_cents = _to_cents(plan_price)
    if plan_cents <= 0:
        return None
    if billing_cycle == "monthly":
        cert_amount = compute_online_certificate_fee(base_certificate_fee)
        cert_cents = _to_cents(cert_amount)
        cert_included = False
    else:
        cert_amount = Decimal("0.00")
        cert_cents = 0
        cert_included = bool(certificate_included_annual)
    total_cents = plan_cents + cert_cents
    total_price = (Decimal(total_cents) / Decimal("100")).quantize(Decimal("0.01"))
    return {
        "kind": kind,
        "id": offer_id,
        "name": name,
        "plan_amount_in_cents": plan_cents,
        "plan_price": f"{(Decimal(plan_cents) / Decimal('100')):.2f}",
        "certificate_amount_in_cents": cert_cents,
        "certificate_price": f"{cert_amount:.2f}",
        "certificate_included": cert_included,
        "amount_in_cents": total_cents,
        "price": f"{total_price:.2f}",
    }


def _resolve_offer(offer_kind: str, offer_id: int, billing_cycle: str) -> dict[str, Any] | None:
    if billing_cycle not in ("monthly", "yearly"):
        return None
    if offer_kind == "bundle":
        bundle = (
            PlanBundle.objects.select_related("billing_plan", "payroll_plan")
            .filter(pk=offer_id, is_active=True)
            .first()
        )
        if not bundle or bundle.quote_only:
            return None
        price = bundle.monthly_price if billing_cycle == "monthly" else bundle.yearly_price
        return _build_offer_pricing(
            kind="bundle",
            offer_id=bundle.id,
            name=f"Combo {bundle.name}",
            billing_cycle=billing_cycle,
            plan_price=price,
            base_certificate_fee=bundle.billing_plan.monthly_certificate_fee,
            certificate_included_annual=bool(bundle.billing_plan.certificate_included_annual),
        )

    plan = Plan.objects.filter(
        pk=offer_id,
        is_active=True,
        catalog_status=Plan.CatalogStatus.PUBLISHED,
    ).first()
    if not plan or plan.quote_only:
        return None
    price = plan.monthly_price if billing_cycle == "monthly" else plan.yearly_price
    return _build_offer_pricing(
        kind="plan",
        offer_id=plan.id,
        name=plan.name,
        billing_cycle=billing_cycle,
        plan_price=price,
        base_certificate_fee=plan.monthly_certificate_fee,
        certificate_included_annual=bool(plan.certificate_included_annual),
    )


def _validate_billing_data(raw: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(raw, dict):
        return None, "Datos de facturación inválidos."

    person_type = str(raw.get("person_type") or "").strip()
    if person_type not in ("juridica", "natural"):
        return None, "Selecciona si eres persona jurídica o persona natural."

    doc_type = str(raw.get("document_type") or "").strip().upper()
    if doc_type not in DIAN_DOCUMENT_TYPES:
        return None, "Tipo de documento inválido para facturación DIAN."

    doc_number = "".join(ch for ch in str(raw.get("document_number") or "") if ch.isdigit())
    if not doc_number or len(doc_number) < 5 or len(doc_number) > 15:
        return None, "Número de documento inválido (solo dígitos, sin puntos ni comas)."

    dv = calculate_nit_verification_digit(doc_number) if doc_type == "NIT" else ""

    legal_name = str(raw.get("legal_name") or "").strip()
    if len(legal_name) < 2:
        return None, "Ingresa la razón social o nombre completo para facturación."

    email = str(raw.get("email") or "").strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        return None, "Ingresa un correo válido para envío de factura electrónica."

    phone = "".join(ch for ch in str(raw.get("phone") or "") if ch.isdigit())
    if len(phone) < 10:
        return None, "Ingresa un número celular válido de 10 dígitos."

    department = str(raw.get("department") or "").strip()
    city = str(raw.get("city") or "").strip()
    address = str(raw.get("address") or "").strip()
    if not department or not city or len(address) < 5:
        return None, "Completa departamento, ciudad y dirección fiscal."

    tax_regime = str(raw.get("tax_regime") or "no_responsable_iva").strip()
    if tax_regime not in DIAN_TAX_REGIMES:
        return None, "Selecciona una responsabilidad fiscal válida."

    return (
        {
            "person_type": person_type,
            "document_type": doc_type,
            "document_number": doc_number,
            "verification_digit": dv,
            "legal_name": legal_name[:200],
            "email": email[:160],
            "phone": phone[-10:],
            "department": department[:100],
            "city": city[:100],
            "address": address[:220],
            "tax_regime": tax_regime,
            "fiscal_responsibilities": str(raw.get("fiscal_responsibilities") or "R-99-PN")[:60],
        },
        None,
    )


def _validate_account_data(raw: Any, billing_data: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(raw, dict) or bool(raw.get("same_as_billing", True)):
        return {
            "same_as_billing": True,
            "document_type": billing_data["document_type"],
            "document_number": billing_data["document_number"],
            "email": billing_data["email"],
            "phone": billing_data["phone"],
        }, None

    first_name = str(raw.get("first_name") or "").strip()
    last_name = str(raw.get("last_name") or "").strip()
    if len(first_name) < 2 or len(last_name) < 2:
        return None, "Completa nombres y apellidos para crear tu cuenta de acceso."

    doc_type = str(raw.get("document_type") or "CC").strip().upper()
    if doc_type not in DIAN_DOCUMENT_TYPES:
        return None, "Selecciona un tipo de documento válido para tu cuenta."

    doc_number = "".join(ch for ch in str(raw.get("document_number") or "") if ch.isdigit())
    if len(doc_number) < 5 or len(doc_number) > 15:
        return None, "Ingresa un número de documento válido para tu cuenta (solo dígitos)."

    email = str(raw.get("email") or "").strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        return None, "Ingresa un correo electrónico válido para recibir tus credenciales de acceso."

    phone = "".join(ch for ch in str(raw.get("phone") or billing_data.get("phone") or "") if ch.isdigit())
    if len(phone) < 10:
        return None, "Ingresa un número celular válido de 10 dígitos para tu cuenta."

    return {
        "same_as_billing": False,
        "first_name": first_name[:120],
        "last_name": last_name[:120],
        "document_type": doc_type,
        "document_number": doc_number[:30],
        "email": email[:160],
        "phone": phone[-10:],
    }, None


def _map_wompi_status(raw_status: str) -> str:
    s = str(raw_status or "").upper()
    if s == "APPROVED":
        return CheckoutOrder.Status.APPROVED
    if s == "DECLINED":
        return CheckoutOrder.Status.DECLINED
    if s == "VOIDED":
        return CheckoutOrder.Status.VOIDED
    if s == "ERROR":
        return CheckoutOrder.Status.ERROR
    return CheckoutOrder.Status.PENDING


def _sync_order_status(order: CheckoutOrder, tx_data: dict[str, Any]) -> CheckoutOrder:
    raw_status = str(tx_data.get("status") or "").upper()
    mapped = _map_wompi_status(raw_status)
    old_status = order.status

    order.wompi_transaction_id = str(tx_data.get("id") or order.wompi_transaction_id)[:120]
    order.wompi_status_raw = raw_status[:40]
    order.status = mapped
    order.status_message = str(tx_data.get("status_message") or "")[:300]
    prev_snapshot = order.wompi_response_snapshot if isinstance(order.wompi_response_snapshot, dict) else {}
    existing_pricing = prev_snapshot.get("pricing") if isinstance(prev_snapshot.get("pricing"), dict) else None
    next_snapshot = {
        "id": tx_data.get("id"),
        "status": raw_status,
        "payment_method_type": tx_data.get("payment_method_type"),
        "finalized_at": tx_data.get("finalized_at"),
    }
    if existing_pricing:
        next_snapshot["pricing"] = existing_pricing
    order.wompi_response_snapshot = next_snapshot
    if mapped == CheckoutOrder.Status.APPROVED and not order.paid_at:
        order.paid_at = timezone.now()
    order.save()

    if mapped == CheckoutOrder.Status.APPROVED:
        try:
            provision_customer_account_for_order(order.id)
        except Exception as exc:
            logger.exception(
                "Checkout provisioning failed for approved order ref=%s error=%s",
                order.reference,
                exc,
            )
            from apps.audit.models import AuditLog
            from apps.audit.services import write_audit_log

            write_audit_log(
                action="checkout_provisioning_failed",
                entity="billing.CheckoutOrder",
                entity_id=None,
                status=AuditLog.STATUS_ERROR,
                message=f"Pago aprobado ({order.reference}), pero falló la activación automática.",
                error_message=str(exc)[:500],
                metadata={
                    "reference": order.reference,
                    "wompi_transaction_id": order.wompi_transaction_id,
                },
            )
        order.refresh_from_db()
    return order


def _build_web_checkout_url(
    cfg: WompiGatewayConfig,
    order: CheckoutOrder,
    integrity_secret: str,
    redirect_url: str,
) -> str:
    params: dict[str, str] = {
        "public-key": cfg.public_key,
        "currency": order.currency,
        "amount-in-cents": str(order.amount_in_cents),
        "reference": order.reference,
        "redirect-url": redirect_url,
    }
    if integrity_secret:
        params["signature:integrity"] = compute_wompi_integrity_signature(
            order.reference, order.amount_in_cents, order.currency, integrity_secret
        )
    billing = order.billing_data or {}
    if billing.get("email"):
        params["customer-data:email"] = str(billing["email"])
    if billing.get("legal_name"):
        params["customer-data:full-name"] = str(billing["legal_name"])
    if billing.get("phone"):
        params["customer-data:phone-number"] = str(billing["phone"])
        params["customer-data:phone-number-prefix"] = "+57"
    if billing.get("document_number"):
        params["customer-data:legal-id"] = str(billing["document_number"])
        params["customer-data:legal-id-type"] = str(billing.get("document_type") or "CC")
    return f"{WOMPI_WEB_CHECKOUT_URL}?{urllib.parse.urlencode(params)}"


def _serialize_public_order(order: CheckoutOrder) -> dict[str, Any]:
    billing = order.billing_data or {}
    holder = resolve_account_holder(order)
    username = (
        order.provisioned_user.username
        if order.provisioned_user_id and order.provisioned_user
        else holder.get("document_number", "")
    )
    method_meta = next((m for m in WOMPI_METHODS_CATALOG if m["key"] == order.selected_method_key), None)
    snapshot = order.wompi_response_snapshot if isinstance(order.wompi_response_snapshot, dict) else {}
    pricing = snapshot.get("pricing") if isinstance(snapshot.get("pricing"), dict) else {}
    plan_cents = int(pricing.get("plan_amount_in_cents") or order.amount_in_cents)
    cert_cents = int(pricing.get("certificate_amount_in_cents") or 0)
    cert_included = bool(pricing.get("certificate_included", False))
    return {
        "id": str(order.id),
        "reference": order.reference,
        "environment": order.environment,
        "offer_kind": order.offer_kind,
        "offer_id": order.offer_id,
        "offer_name": order.offer_name,
        "billing_cycle": order.billing_cycle,
        "currency": order.currency,
        "amount_in_cents": order.amount_in_cents,
        "amount_cop": order.amount_in_cents // 100,
        "pricing_summary": {
            "plan_amount_in_cents": plan_cents,
            "certificate_amount_in_cents": cert_cents,
            "certificate_included": cert_included,
            "total_amount_in_cents": order.amount_in_cents,
        },
        "selected_method_key": order.selected_method_key,
        "selected_method_label": method_meta["label"] if method_meta else (order.wompi_payment_type or "Wompi"),
        "wompi_payment_type": order.wompi_payment_type,
        "wompi_transaction_id": order.wompi_transaction_id,
        "status": order.status,
        "wompi_status_raw": order.wompi_status_raw,
        "status_message": order.status_message,
        "payment_url": order.wompi_payment_link_url,
        "paid_at": order.paid_at,
        "created_at": order.created_at,
        "welcome_email_sent": bool(order.welcome_email_sent_at),
        "account_created": bool(order.provisioned_user_id),
        "subscription_created": bool(order.provisioned_subscription_id),
        "provisioned": bool(order.provisioned_user_id and order.provisioned_subscription_id),
        "billing_summary": {
            "person_type": billing.get("person_type", ""),
            "document_type": billing.get("document_type", ""),
            "document_number": billing.get("document_number", ""),
            "verification_digit": billing.get("verification_digit", ""),
            "legal_name": billing.get("legal_name", ""),
            "email": billing.get("email", ""),
            "department": billing.get("department", ""),
            "city": billing.get("city", ""),
            "address": billing.get("address", ""),
            "tax_regime": billing.get("tax_regime", ""),
        },
        "account_summary": {
            "same_as_billing": bool((order.account_data or {}).get("same_as_billing", True)),
            "full_name": holder.get("full_name", ""),
            "email": holder.get("email", ""),
            "username": username,
            "document_type": holder.get("document_type", ""),
            "document_number": holder.get("document_number", ""),
        },
        "subscription_summary": (
            {
                "id": order.provisioned_subscription.id,
                "status": order.provisioned_subscription.status,
                "period_start": order.provisioned_subscription.current_period_start,
                "next_billing_date": order.provisioned_subscription.current_period_end,
                "matias_sync_status": order.provisioned_subscription.matias_sync_status,
                "matias_assigned_documents": order.provisioned_subscription.matias_assigned_documents,
            }
            if order.provisioned_subscription_id and order.provisioned_subscription
            else None
        ),
    }


class PublicWompiMethodsView(APIView):
    """Returns ONLY the enabled Wompi payment methods & safe public metadata."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        cfg = WompiGatewayConfig.objects.filter(singleton_key="wompi").first()
        if not cfg:
            return Response(
                {
                    "is_enabled": False,
                    "ready_for_online_payment": False,
                    "environment": "sandbox",
                    "public_key": "",
                    "merchant_name": "",
                    "methods": [],
                    "acceptance": {},
                    "reason": "Wompi aún no está configurado en el panel de administración.",
                }
            )

        enabled_map = cfg.normalized_methods()
        methods = [
            {
                "key": item["key"],
                "label": item["label"],
                "wompi_code": item["wompi_code"],
                "category": item["category"],
            }
            for item in WOMPI_METHODS_CATALOG
            if enabled_map.get(item["key"], False)
        ]

        has_integrity = bool(cfg.encrypted_integrity_secret)
        has_private = bool(cfg.encrypted_private_key)
        ready = bool(cfg.is_enabled and cfg.public_key and len(methods) > 0 and (has_integrity or has_private))

        if ready:
            reason = ""
        elif not cfg.is_enabled:
            reason = "La pasarela Wompi está pausada en Configuración → Métodos de pago. Activa el interruptor para habilitar cobros."
        elif not cfg.public_key:
            reason = "Falta la llave pública de Wompi en Configuración → Métodos de pago."
        elif not (has_integrity or has_private):
            reason = "Falta el Secreto de Integridad o la Llave Privada de Wompi en Configuración → Métodos de pago."
        else:
            reason = "No hay medios de pago activos en Configuración → Métodos de pago."

        acceptance = _fetch_merchant_acceptance(cfg) if (cfg.is_enabled and cfg.public_key) else {}

        return Response(
            {
                "is_enabled": cfg.is_enabled,
                "ready_for_online_payment": ready,
                "can_charge_direct_api": bool(ready and has_private and has_integrity),
                "environment": cfg.environment,
                "public_key": cfg.public_key if cfg.is_enabled else "",
                "merchant_name": acceptance.get("merchant_name") or cfg.merchant_name or "Nuvvi",
                "methods": methods if cfg.is_enabled else [],
                "acceptance": {
                    "presigned_acceptance": acceptance.get("presigned_acceptance") or {},
                    "presigned_personal_data_auth": acceptance.get("presigned_personal_data_auth") or {},
                },
                "reason": reason,
            }
        )


class PublicWompiPseBanksView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        cfg = WompiGatewayConfig.objects.filter(singleton_key="wompi").first()
        if not cfg or not cfg.is_enabled or not cfg.public_key:
            return Response({"banks": []})

        cache_key = f"wompi_pse_banks_{cfg.environment}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response({"banks": cached})

        url = f"{_wompi_api_base(cfg.environment)}/pse/financial_institutions"
        code, body = _http_json(url, method="GET", bearer_token=cfg.public_key, timeout=8)
        if code == 200:
            raw_list = body.get("data") or []
            banks = [
                {
                    "code": str(item.get("financial_institution_code") or ""),
                    "name": str(item.get("financial_institution_name") or ""),
                }
                for item in raw_list
                if item.get("financial_institution_code") and item.get("financial_institution_name")
            ]
            cache.set(cache_key, banks, timeout=1800)
            return Response({"banks": banks})
        return Response({"banks": []}, status=status.HTTP_200_OK)


def validate_checkout_identity_conflicts(
    billing_data: dict[str, Any],
    account_data: dict[str, Any],
    *,
    environment: str,
) -> tuple[str, str] | None:
    """Valida conflictos de correo/documento ANTES de crear la orden o cobrar en Wompi.

    - Nunca reasigna correos de terceros automáticamente ni vincula clientes por correo.
    - Retorna ``(code, message)`` si hay conflicto (HTTP 409), o ``None`` si puede continuar.
    """
    from apps.accounts.models import User
    from apps.companies.models import Company
    from apps.companies.services import (
        CompanyApplicationService,
        is_parent_company,
        normalize_email,
        normalize_nit,
    )

    billing_nit = normalize_nit(billing_data.get("document_number") or "")
    billing_email = normalize_email(billing_data.get("email") or "")
    same_as_billing = bool(account_data.get("same_as_billing", True))
    account_nit = billing_nit if same_as_billing else normalize_nit(account_data.get("document_number") or billing_nit)
    account_email = billing_email if same_as_billing else normalize_email(account_data.get("email") or billing_email)

    env = "production" if environment == "production" else "sandbox"

    # 1. Local Company email conflict with a DIFFERENT document (active or archived)
    if billing_email:
        local_company = (
            Company.objects.filter(environment=env, is_platform_issuer=False, email__iexact=billing_email)
            .first()
        )
        if local_company is not None and (not billing_nit or normalize_nit(local_company.nit) != billing_nit):
            return (
                "email_conflict_local",
                f"El correo {billing_email} ya está registrado con otro número de documento. "
                "Por seguridad, ingresa un correo diferente o contacta a soporte antes de pagar.",
            )

    # 2. Local User email conflict with a DIFFERENT document
    for check_email, check_nit in ((billing_email, billing_nit), (account_email, account_nit)):
        if not check_email:
            continue
        existing_user = User.objects.filter(email__iexact=check_email).first()
        if existing_user is not None and not existing_user.is_staff and not existing_user.is_superuser:
            user_doc = normalize_nit(existing_user.identification_number or "")
            if user_doc and check_nit and user_doc != check_nit:
                return (
                    "user_email_conflict",
                    f"El correo {check_email} ya pertenece a otra cuenta con diferente documento. "
                    "Por favor usa un correo distinto o contacta a soporte antes de pagar.",
                )

    # 3. Remote MATIAS email conflict (active AND disabled/archived customers)
    try:
        svc = CompanyApplicationService(environment=env, user=None, request=None)
        if svc.connection and svc.connection.enabled:
            items, resp = svc.list_all_remote_companies()
            if resp.get("ok"):
                from apps.companies.services import extract_remote_company

                for raw in items:
                    remote = extract_remote_company(raw)
                    if is_parent_company(remote, svc.connection):
                        continue
                    remote_email = normalize_email(remote.get("email") or "")
                    remote_nit = normalize_nit(remote.get("nit") or "")
                    if billing_email and remote_email == billing_email and billing_nit and remote_nit != billing_nit:
                        state_label = "archivada" if not remote.get("enabled") else "activa"
                        return (
                            "email_conflict_matias",
                            f"El correo {billing_email} ya está registrado en el proveedor de facturación "
                            f"con otro documento (ficha {state_label}). "
                            "Usa un correo diferente antes de realizar el pago o contacta a soporte.",
                        )
    except Exception as exc:
        logger.warning(
            "Pre-checkout MATIAS email conflict check skipped env=%s error=%s",
            env,
            exc,
        )

    return None


class PublicCheckoutOrderCreateView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [CheckoutThrottle]

    @transaction.atomic
    def post(self, request):
        offer_kind = str(request.data.get("offer_kind") or "").strip()
        billing_cycle = str(request.data.get("billing_cycle") or "monthly").strip()
        try:
            offer_id = int(request.data.get("offer_id"))
        except (TypeError, ValueError):
            return Response({"detail": "Debes seleccionar un plan o combo válido."}, status=status.HTTP_400_BAD_REQUEST)

        resolved = _resolve_offer(offer_kind, offer_id, billing_cycle)
        if not resolved:
            return Response(
                {"detail": "El plan o combo seleccionado no está disponible para compra en línea."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        billing_data, billing_err = _validate_billing_data(request.data.get("billing_data") or {})
        if billing_err or not billing_data:
            return Response({"detail": billing_err}, status=status.HTTP_400_BAD_REQUEST)

        account_data, account_err = _validate_account_data(request.data.get("account_data"), billing_data)
        if account_err or not account_data:
            return Response({"detail": account_err}, status=status.HTTP_400_BAD_REQUEST)

        cfg = WompiGatewayConfig.objects.filter(singleton_key="wompi").first()
        checkout_env = str(getattr(settings, "DIAN_ENVIRONMENT", "") or (cfg.environment if cfg else "sandbox") or "sandbox")
        if checkout_env not in ("sandbox", "production"):
            checkout_env = "sandbox"

        conflict = validate_checkout_identity_conflicts(
            billing_data,
            account_data,
            environment=checkout_env,
        )
        if conflict is not None:
            conflict_code, conflict_msg = conflict
            return Response(
                {"detail": conflict_msg, "code": conflict_code},
                status=status.HTTP_409_CONFLICT,
            )

        method_key = str(request.data.get("payment_method_key") or "").strip()

        method_meta = next((m for m in WOMPI_METHODS_CATALOG if m["key"] == method_key), None)
        wompi_code = method_meta["wompi_code"] if method_meta else ""

        if cfg and cfg.is_enabled and method_key:
            enabled = cfg.normalized_methods()
            if not method_meta or not enabled.get(method_key, False):
                return Response(
                    {"detail": "El método de pago seleccionado no está habilitado actualmente."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Link to lead when session_token is provided
        lead = None
        session_token = str(request.data.get("session_token") or "").strip()
        if session_token:
            try:
                parsed_token = uuid.UUID(session_token)
                lead = Lead.objects.filter(session_token=parsed_token).first()
            except ValueError:
                lead = None

        reference = f"NVV-{timezone.now().strftime('%y%m%d')}-{uuid.uuid4().hex[:8].upper()}"

        order = CheckoutOrder.objects.create(
            reference=reference,
            lead=lead,
            environment=cfg.environment if cfg else "sandbox",
            offer_kind=resolved["kind"],
            offer_id=resolved["id"],
            offer_name=resolved["name"],
            billing_cycle=billing_cycle,
            currency="COP",
            amount_in_cents=resolved["amount_in_cents"],
            selected_method_key=method_key,
            wompi_payment_type=wompi_code,
            status=CheckoutOrder.Status.PENDING,
            billing_data=billing_data,
            account_data=account_data,
            wompi_response_snapshot={
                "pricing": {
                    "plan_amount_in_cents": resolved["plan_amount_in_cents"],
                    "plan_price": resolved["plan_price"],
                    "certificate_amount_in_cents": resolved["certificate_amount_in_cents"],
                    "certificate_price": resolved["certificate_price"],
                    "certificate_included": resolved["certificate_included"],
                    "total_amount_in_cents": resolved["amount_in_cents"],
                }
            },
        )

        if lead:
            lead.funnel_stage = Lead.FunnelStage.PENDING_PAYMENT
            lead.billing_cycle = billing_cycle
            lead.selected_offer = {
                "kind": resolved["kind"],
                "id": resolved["id"],
                "name": resolved["name"],
                "billingCycle": billing_cycle,
                "price": resolved["plan_price"],
                "certificatePrice": resolved["certificate_price"],
                "totalPrice": resolved["price"],
                "quoteOnly": False,
            }
            lead.last_activity_at = timezone.now()
            lead.save(
                update_fields=["funnel_stage", "billing_cycle", "selected_offer", "last_activity_at", "updated_at"]
            )
            LeadActivity.objects.create(
                lead=lead,
                activity_type=LeadActivity.ActivityType.STAGE_UPDATED,
                description=f"Orden de pago creada ({reference} · {resolved['name']}).",
                metadata={"reference": reference, "method": method_key},
            )

        frontend_base = str(settings.FRONTEND_BASE_URL or "http://localhost:8002").rstrip("/")
        redirect_url = f"{frontend_base}/pago/resultado?ref={urllib.parse.quote(reference)}"

        integrity_secret = _safe_decrypt(cfg.encrypted_integrity_secret) if cfg else ""
        web_checkout_url = ""
        if cfg and cfg.is_enabled and cfg.public_key:
            web_checkout_url = _build_web_checkout_url(cfg, order, integrity_secret, redirect_url)
            order.wompi_payment_link_url = web_checkout_url
            order.save(update_fields=["wompi_payment_link_url", "updated_at"])

        return Response(
            {
                "order": _serialize_public_order(order),
                "web_checkout_url": web_checkout_url,
                "redirect_url": redirect_url,
                "wompi_ready": bool(cfg and cfg.is_enabled and cfg.public_key),
            },
            status=status.HTTP_201_CREATED,
        )


class PublicCheckoutChargeView(APIView):
    """Charges a CheckoutOrder directly via Wompi POST /v1/transactions (server-side private key)."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [CheckoutThrottle]

    def post(self, request, reference: str):
        order = CheckoutOrder.objects.filter(reference=reference).first()
        if not order:
            return Response({"detail": "Orden de pago no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        if order.status == CheckoutOrder.Status.APPROVED:
            return Response({"order": _serialize_public_order(order), "already_paid": True})

        cfg = WompiGatewayConfig.objects.filter(singleton_key="wompi").first()
        if not cfg or not cfg.is_enabled or not cfg.public_key:
            return Response(
                {"detail": "La pasarela Wompi no está habilitada en este momento."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        private_key = _safe_decrypt(cfg.encrypted_private_key)
        integrity_secret = _safe_decrypt(cfg.encrypted_integrity_secret)
        if not private_key or not integrity_secret:
            return Response(
                {
                    "detail": "Faltan credenciales privadas de Wompi para cobro directo. Usa el checkout seguro de Wompi.",
                    "web_checkout_url": order.wompi_payment_link_url,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        acceptance_token = str(request.data.get("acceptance_token") or "").strip()
        accept_personal_auth = str(request.data.get("accept_personal_auth") or "").strip()
        if not acceptance_token:
            return Response(
                {"detail": "Debes aceptar los términos y políticas de Wompi para continuar."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        payment_type = str(order.wompi_payment_type or "").upper()
        billing = order.billing_data or {}
        payment_input = request.data.get("payment_data") or {}
        payment_method_payload: dict[str, Any] = {}

        if payment_type == "CARD":
            card_token = str(payment_input.get("token") or "").strip()
            installments = int(payment_input.get("installments") or 1)
            if not card_token:
                return Response({"detail": "Token de tarjeta inválido."}, status=status.HTTP_400_BAD_REQUEST)
            payment_method_payload = {
                "type": "CARD",
                "token": card_token,
                "installments": max(1, min(36, installments)),
            }
        elif payment_type == "NEQUI":
            phone = "".join(ch for ch in str(payment_input.get("phone_number") or billing.get("phone") or "") if ch.isdigit())
            if len(phone) != 10:
                return Response({"detail": "Ingresa un número Nequi válido de 10 dígitos."}, status=status.HTTP_400_BAD_REQUEST)
            payment_method_payload = {"type": "NEQUI", "phone_number": phone}
        elif payment_type == "PSE":
            bank_code = str(payment_input.get("financial_institution_code") or "").strip()
            if not bank_code:
                return Response({"detail": "Selecciona tu banco para pagar con PSE."}, status=status.HTTP_400_BAD_REQUEST)
            user_type = 1 if billing.get("person_type") == "juridica" else 0
            doc_type = str(billing.get("document_type") or "CC").upper()
            if doc_type not in {"CC", "NIT", "CE", "PP", "TI"}:
                doc_type = "CC"
            payment_method_payload = {
                "type": "PSE",
                "user_type": user_type,
                "user_legal_id_type": doc_type,
                "user_legal_id": str(billing.get("document_number") or "").strip(),
                "financial_institution_code": bank_code,
                "payment_description": _sanitize_payment_description(f"Suscripcion {order.offer_name} Nuvvi"),
            }
        elif payment_type == "BANCOLOMBIA_TRANSFER":
            payment_method_payload = {
                "type": "BANCOLOMBIA_TRANSFER",
                "user_type": "PERSON",
                "payment_description": _sanitize_payment_description(f"Suscripcion {order.offer_name} Nuvvi"),
            }
        elif payment_type == "BANCOLOMBIA_QR":
            payment_method_payload = {
                "type": "BANCOLOMBIA_QR",
                "payment_description": _sanitize_payment_description(f"Suscripcion {order.offer_name} Nuvvi"),
            }
        else:
            # Methods best handled via official hosted Wompi Web Checkout
            return Response(
                {
                    "order": _serialize_public_order(order),
                    "use_web_checkout": True,
                    "web_checkout_url": order.wompi_payment_link_url,
                }
            )

        frontend_base = str(settings.FRONTEND_BASE_URL or "http://localhost:8002").rstrip("/")
        redirect_url = f"{frontend_base}/pago/resultado?ref={urllib.parse.quote(order.reference)}"

        signature = compute_wompi_integrity_signature(
            order.reference, order.amount_in_cents, order.currency, integrity_secret
        )

        customer_data: dict[str, Any] = {}
        full_name = str(billing.get("legal_name") or "").strip()
        if full_name:
            customer_data["full_name"] = full_name
        phone_e164 = _normalize_wompi_phone(str(billing.get("phone") or ""))
        if phone_e164:
            customer_data["phone_number"] = phone_e164
        legal_id = str(billing.get("document_number") or "").strip()
        legal_id_type = str(billing.get("document_type") or "CC").upper()
        if legal_id and legal_id_type in {"CC", "NIT", "CE", "PP", "TI"}:
            customer_data["legal_id"] = legal_id
            customer_data["legal_id_type"] = legal_id_type

        tx_payload: dict[str, Any] = {
            "acceptance_token": acceptance_token,
            "amount_in_cents": order.amount_in_cents,
            "currency": order.currency,
            "customer_email": str(billing.get("email") or "").strip(),
            "reference": order.reference,
            "signature": signature,
            "payment_method": payment_method_payload,
            "redirect_url": redirect_url,
        }
        if customer_data:
            tx_payload["customer_data"] = customer_data
        if accept_personal_auth:
            tx_payload["accept_personal_auth"] = accept_personal_auth

        url = f"{_wompi_api_base(cfg.environment)}/transactions"
        code, body = _http_json(url, method="POST", payload=tx_payload, bearer_token=private_key, timeout=18)

        if code not in (200, 201):
            err_msg, err_type = _extract_wompi_error(body)
            logger.warning(
                "Wompi /transactions rejected ref=%s env=%s method=%s status=%s type=%s detail=%s redirect=%s",
                order.reference,
                cfg.environment,
                payment_type,
                code,
                err_type,
                err_msg,
                redirect_url,
            )
            order.status = CheckoutOrder.Status.ERROR
            order.status_message = err_msg[:300]
            order.save(update_fields=["status", "status_message", "updated_at"])
            # Evita devolver 502 para errores 4xx de Wompi: proxies como Cloudflare
            # reemplazan respuestas 502 por páginas HTML sin CORS (el navegador ve "Network Error").
            http_status = (
                status.HTTP_422_UNPROCESSABLE_ENTITY
                if code == 422
                else status.HTTP_400_BAD_REQUEST
                if 400 <= code < 500
                else status.HTTP_503_SERVICE_UNAVAILABLE
            )
            return Response(
                {
                    "detail": order.status_message,
                    "wompi_error_type": err_type,
                    "wompi_status": code,
                    "order": _serialize_public_order(order),
                },
                status=http_status,
            )

        tx_data = body.get("data") or {}
        async_url = str((tx_data.get("payment_method") or {}).get("extra", {}).get("async_payment_url") or "")
        if async_url:
            order.wompi_payment_link_url = async_url
        _sync_order_status(order, tx_data)

        return Response(
            {
                "order": _serialize_public_order(order),
                "async_payment_url": async_url,
                "transaction": {
                    "id": tx_data.get("id"),
                    "status": tx_data.get("status"),
                    "status_message": tx_data.get("status_message"),
                    "extra": (tx_data.get("payment_method") or {}).get("extra") or {},
                },
            },
            status=status.HTTP_201_CREATED,
        )


class PublicCheckoutOrderStatusView(APIView):
    """Server-side verification of transaction status (never trusts redirect URL params alone)."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request, reference: str):
        order = CheckoutOrder.objects.filter(reference=reference).first()
        if not order:
            return Response({"detail": "Orden no encontrada."}, status=status.HTTP_404_NOT_FOUND)

        tx_id = str(request.query_params.get("id") or order.wompi_transaction_id or "").strip()
        cfg = WompiGatewayConfig.objects.filter(singleton_key="wompi").first()

        if (
            tx_id
            and cfg
            and cfg.public_key
            and order.status not in (CheckoutOrder.Status.APPROVED, CheckoutOrder.Status.VOIDED)
        ):
            url = f"{_wompi_api_base(cfg.environment)}/transactions/{urllib.parse.quote(tx_id)}"
            code, body = _http_json(url, method="GET", timeout=10)
            if code == 200:
                tx_data = body.get("data") or {}
                if str(tx_data.get("reference") or "") == order.reference:
                    _sync_order_status(order, tx_data)
        elif (
            order.status == CheckoutOrder.Status.APPROVED
            and (
                not order.provisioned_user_id
                or not order.provisioned_subscription_id
                or not order.welcome_email_sent_at
            )
        ):
            # Recuperación automática e idempotente de órdenes ya aprobadas sin activar.
            try:
                provision_customer_account_for_order(order.id)
                order.refresh_from_db()
            except Exception as exc:
                logger.exception(
                    "Checkout provisioning retry failed ref=%s error=%s",
                    order.reference,
                    exc,
                )

        return Response({"order": _serialize_public_order(order)})


class WompiWebhookView(APIView):
    """Official Wompi Events webhook verified by SHA-256 checksum."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        cfg = WompiGatewayConfig.objects.filter(singleton_key="wompi").first()
        events_secret = _safe_decrypt(cfg.encrypted_events_secret) if cfg else ""
        header_checksum = request.META.get("HTTP_X_EVENT_CHECKSUM", "")

        if not events_secret:
            return Response({"detail": "Webhook events secret not configured."}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        payload = request.data if isinstance(request.data, dict) else {}
        if not verify_wompi_event_checksum(payload, events_secret, header_checksum):
            return Response({"detail": "Invalid event checksum."}, status=status.HTTP_401_UNAUTHORIZED)

        event_name = str(payload.get("event") or "")
        if event_name == "transaction.updated":
            tx_data = ((payload.get("data") or {}).get("transaction")) or {}
            ref = str(tx_data.get("reference") or "").strip()
            if ref:
                order = CheckoutOrder.objects.filter(reference=ref).first()
                if order:
                    _sync_order_status(order, tx_data)

        return Response({"received": True})
