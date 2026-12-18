from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any

from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.audit.models import AuditLog
from apps.audit.services import write_audit_log
from apps.dian.matias_service import decrypt_secret, encrypt_secret

from .models import WOMPI_DEFAULT_METHODS, WompiGatewayConfig

WOMPI_METHODS_CATALOG: list[dict[str, str]] = [
    {"key": "visa", "label": "Visa", "wompi_code": "CARD", "category": "Tarjetas"},
    {"key": "mastercard", "label": "Mastercard", "wompi_code": "CARD", "category": "Tarjetas"},
    {"key": "amex", "label": "Amex", "wompi_code": "CARD", "category": "Tarjetas"},
    {"key": "bancolombia_button", "label": "Botón Bancolombia", "wompi_code": "BANCOLOMBIA_TRANSFER", "category": "Transferencia"},
    {"key": "qr_code", "label": "Código QR", "wompi_code": "BANCOLOMBIA_QR", "category": "QR"},
    {"key": "nequi", "label": "Nequi", "wompi_code": "NEQUI", "category": "Billeteras"},
    {"key": "bnpl", "label": "Compra y Paga Después", "wompi_code": "BANCOLOMBIA_BNPL", "category": "Financiación"},
    {"key": "corresponsales", "label": "Corresponsales", "wompi_code": "BANCOLOMBIA_COLLECT", "category": "Efectivo"},
    {"key": "pse", "label": "PSE", "wompi_code": "PSE", "category": "Débito bancario"},
    {"key": "daviplata", "label": "Daviplata", "wompi_code": "DAVIPLATA", "category": "Billeteras"},
    {"key": "supay", "label": "SU+Pay", "wompi_code": "SU_PLUS", "category": "Financiación"},
]


class IsSuperAdmin(permissions.BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(user and user.is_authenticated and (user.is_superuser or getattr(user, "admin_role", "") == "superadmin"))


def _mask_secret(encrypted_val: str) -> str:
    if not encrypted_val:
        return ""
    try:
        raw = decrypt_secret(encrypted_val)
    except Exception:
        return "••••••••"
    if not raw:
        return ""
    if len(raw) <= 12:
        return "••••••••"
    return f"{raw[:10]}••••••••{raw[-4:]}"


def _serialize_wompi(cfg: WompiGatewayConfig) -> dict[str, Any]:
    methods = cfg.normalized_methods()
    plan_codes = set(cfg.plan_accepted_methods or [])
    return {
        "environment": cfg.environment,
        "is_enabled": cfg.is_enabled,
        "public_key": cfg.public_key,
        "has_private_key": bool(cfg.encrypted_private_key),
        "private_key_masked": _mask_secret(cfg.encrypted_private_key),
        "has_events_secret": bool(cfg.encrypted_events_secret),
        "events_secret_masked": _mask_secret(cfg.encrypted_events_secret),
        "has_integrity_secret": bool(cfg.encrypted_integrity_secret),
        "integrity_secret_masked": _mask_secret(cfg.encrypted_integrity_secret),
        "enabled_methods": methods,
        "plan_accepted_methods": list(cfg.plan_accepted_methods or []),
        "merchant_name": cfg.merchant_name,
        "last_tested_at": cfg.last_tested_at,
        "last_test_ok": cfg.last_test_ok,
        "last_test_message": cfg.last_test_message,
        "updated_at": cfg.updated_at,
        "methods_catalog": [
            {
                **item,
                "enabled": bool(methods.get(item["key"], False)),
                "in_plan": item["wompi_code"] in plan_codes if plan_codes else None,
            }
            for item in WOMPI_METHODS_CATALOG
        ],
    }


def _validate_prefixes(env: str, public_key: str, private_key: str, events_secret: str, integrity_secret: str) -> str | None:
    expected = (
        ("pub_test_", "prv_test_", "test_events_", "test_integrity_", "Sandbox")
        if env == WompiGatewayConfig.Environment.SANDBOX
        else ("pub_prod_", "prv_prod_", "prod_events_", "prod_integrity_", "Producción")
    )
    pub_p, prv_p, evt_p, int_p, label = expected
    if public_key and not public_key.startswith(pub_p):
        return f"La Llave Pública de {label} debe iniciar con '{pub_p}'."
    if private_key and not private_key.startswith(prv_p):
        return f"La Llave Privada de {label} debe iniciar con '{prv_p}'."
    if events_secret and not events_secret.startswith(evt_p):
        return f"El Secreto de Eventos de {label} debe iniciar con '{evt_p}'."
    if integrity_secret and not integrity_secret.startswith(int_p):
        return f"El Secreto de Integridad de {label} debe iniciar con '{int_p}'."
    return None


class WompiConfigView(APIView):
    permission_classes = [IsSuperAdmin]

    def get(self, request):
        cfg, _ = WompiGatewayConfig.objects.get_or_create(singleton_key="wompi")
        return Response(_serialize_wompi(cfg))

    def put(self, request):
        cfg, _ = WompiGatewayConfig.objects.get_or_create(singleton_key="wompi")
        env = str(request.data.get("environment") or cfg.environment).strip()
        if env not in {WompiGatewayConfig.Environment.SANDBOX, WompiGatewayConfig.Environment.PRODUCTION}:
            return Response({"detail": "Ambiente inválido (usa sandbox o production)."}, status=status.HTTP_400_BAD_REQUEST)

        public_key = str(request.data.get("public_key") if "public_key" in request.data else cfg.public_key).strip()
        private_key = str(request.data.get("private_key") or "").strip()
        events_secret = str(request.data.get("events_secret") or "").strip()
        integrity_secret = str(request.data.get("integrity_secret") or "").strip()

        err = _validate_prefixes(env, public_key, private_key, events_secret, integrity_secret)
        if err:
            return Response({"detail": err}, status=status.HTTP_400_BAD_REQUEST)

        cfg.environment = env
        if "is_enabled" in request.data:
            cfg.is_enabled = bool(request.data.get("is_enabled"))
        cfg.public_key = public_key
        if private_key:
            cfg.encrypted_private_key = encrypt_secret(private_key)
        if events_secret:
            cfg.encrypted_events_secret = encrypt_secret(events_secret)
        if integrity_secret:
            cfg.encrypted_integrity_secret = encrypt_secret(integrity_secret)

        if isinstance(request.data.get("enabled_methods"), dict):
            merged = cfg.normalized_methods()
            for key in WOMPI_DEFAULT_METHODS:
                if key in request.data["enabled_methods"]:
                    merged[key] = bool(request.data["enabled_methods"][key])
            cfg.enabled_methods = merged

        cfg.updated_by = request.user
        cfg.save()

        write_audit_log(
            request=request,
            actor=request.user,
            action="wompi_config_updated",
            entity="WompiGatewayConfig",
            entity_id=None,
            status=AuditLog.STATUS_SUCCESS,
            message=f"Configuración de Wompi ({env}) actualizada.",
            metadata={"environment": env, "is_enabled": cfg.is_enabled},
        )
        return Response(_serialize_wompi(cfg))


class WompiToggleMethodView(APIView):
    permission_classes = [IsSuperAdmin]

    def post(self, request):
        cfg, _ = WompiGatewayConfig.objects.get_or_create(singleton_key="wompi")
        method_key = str(request.data.get("method") or "").strip()
        if method_key not in WOMPI_DEFAULT_METHODS:
            return Response({"detail": f"Método de pago no reconocido: {method_key}"}, status=status.HTTP_400_BAD_REQUEST)
        methods = cfg.normalized_methods()
        next_val = bool(request.data["enabled"]) if "enabled" in request.data else not methods[method_key]
        methods[method_key] = next_val
        cfg.enabled_methods = methods
        cfg.updated_by = request.user
        cfg.save(update_fields=["enabled_methods", "updated_by", "updated_at"])
        return Response(_serialize_wompi(cfg))


class WompiTestConnectionView(APIView):
    permission_classes = [IsSuperAdmin]

    def post(self, request):
        cfg, _ = WompiGatewayConfig.objects.get_or_create(singleton_key="wompi")
        if not cfg.public_key:
            return Response({"detail": "Configura y guarda primero la Llave Pública de Wompi."}, status=status.HTTP_400_BAD_REQUEST)

        base_url = (
            "https://sandbox.wompi.co/v1"
            if cfg.environment == WompiGatewayConfig.Environment.SANDBOX
            else "https://production.wompi.co/v1"
        )
        url = f"{base_url}/merchants/{cfg.public_key}"
        req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})

        started = time.monotonic()
        ok = False
        message = ""
        accepted_codes: list[str] = []
        merchant_name = ""

        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                payload = json.loads(raw) if raw else {}
                data = payload.get("data") or {}
                merchant_name = str(data.get("name") or "")[:180]
                accepted_codes = [str(c) for c in (data.get("accepted_payment_methods") or [])]
                ok = True
                message = f"Conexión verificada con Wompi ({merchant_name or cfg.environment})."
        except urllib.error.HTTPError as exc:
            message = f"Wompi respondió HTTP {exc.code}. Verifica la Llave Pública y el ambiente."
        except Exception as exc:
            message = f"No se pudo conectar con Wompi: {exc}"[:300]

        latency_ms = max(1, int((time.monotonic() - started) * 1000))
        cfg.last_tested_at = timezone.now()
        cfg.last_test_ok = ok
        cfg.last_test_message = message[:300]
        if ok:
            cfg.merchant_name = merchant_name
            cfg.plan_accepted_methods = accepted_codes
            if bool(request.data.get("auto_enable_plan_methods", True)) and accepted_codes:
                accepted_set = set(accepted_codes)
                methods = cfg.normalized_methods()
                for item in WOMPI_METHODS_CATALOG:
                    if item["wompi_code"] in accepted_set:
                        methods[item["key"]] = True
                cfg.enabled_methods = methods
        cfg.updated_by = request.user
        cfg.save()

        return Response(
            {
                "ok": ok,
                "latency_ms": latency_ms,
                "message": message,
                "config": _serialize_wompi(cfg),
            },
            status=status.HTTP_200_OK if ok else status.HTTP_502_BAD_GATEWAY,
        )
