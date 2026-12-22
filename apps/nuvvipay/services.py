"""Servicios de dominio de NuvviPay: suscripción, vinculación, movimientos y broadcast."""
from __future__ import annotations

import hashlib
import logging
import secrets
import uuid
from datetime import datetime, time, timedelta

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied
from rest_framework_simplejwt.authentication import JWTAuthentication

from apps.companies.models import Company
from apps.subscriptions.models import Subscription
from apps.tenants.models import TenantUser
from apps.tenants.portal_access import authorized_companies

from .models import NuvviPayConfig, NuvviPayDevice, NuvviPayMovement, NuvviPayPairingCode
from .parsing import parse_payment_text
from .voice import (
    DEFAULT_VOICE,
    VOICE_CACHE_TTL_SECONDS,
    VOICE_CATALOG,
    build_payment_announcement_text,
    resolve_voice,
)

logger = logging.getLogger("django")

PAIRING_TTL_MINUTES = 10
ONLINE_TTL_SECONDS = 90
PAIRING_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
STATUS_LABELS = {
    "pending": "Pendiente",
    "active": "Activa",
    "past_due": "Vencida",
    "inactive": "Inactiva",
    "archived": "Archivada",
    "trialing": "Prueba",
    "suspended": "Suspendida",
    "canceled": "Cancelada",
    "expired": "Expirada",
}


class NuvviPayError(Exception):
    """Error de dominio con código estable para API y WebSocket."""

    def __init__(self, code: str, detail: str, status_code: int = 400, extra: dict | None = None):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status_code = status_code
        self.extra = extra or {}

    def as_dict(self) -> dict:
        payload = {"code": self.code, "detail": self.detail}
        payload.update(self.extra)
        return payload


def company_group_name(company_id) -> str:
    return f"nuvvipay_company_{str(company_id).replace('-', '')}"


def _iso(value):
    return value.isoformat() if value else None


def _role_info(user, company: Company) -> tuple[str, str]:
    if company.owner_user_id == user.id:
        return TenantUser.Role.OWNER, TenantUser.Role.OWNER.label
    membership = TenantUser.objects.filter(
        tenant=company.tenant,
        user=user,
        is_active=True,
    ).first()
    if not membership:
        raise PermissionDenied("No tienes autorización para operar sobre esta empresa.")
    return membership.role, membership.get_role_display()


def resolve_company_for_user(user, company_id=None):
    """Resuelve una empresa autorizada (nunca confía en un company_id arbitrario)."""
    companies = authorized_companies(user)
    if company_id:
        try:
            uuid.UUID(str(company_id))
        except (ValueError, TypeError) as exc:
            raise PermissionDenied("No tienes autorización para acceder a esta empresa.") from exc
        company = companies.filter(pk=company_id).first()
        if not company:
            raise PermissionDenied("No tienes autorización para acceder a esta empresa.")
    else:
        listed = list(companies[:2])
        if not listed:
            raise PermissionDenied("No tienes una empresa activa asociada.")
        company = listed[0]
    role, role_label = _role_info(user, company)
    return company, company.tenant, role, role_label


def get_company_for_user(user, company_id=None):
    return resolve_company_for_user(user, company_id)[0]


def get_or_create_config(company: Company) -> NuvviPayConfig:
    config, _ = NuvviPayConfig.objects.get_or_create(company=company)
    return config


def serialize_config(config: NuvviPayConfig) -> dict:
    return {
        "is_active": config.is_active,
        "capture_notifications": config.capture_notifications,
        "capture_sms": config.capture_sms,
        "local_alerts_enabled": config.local_alerts_enabled,
        "voice_id": resolve_voice(config.voice_id),
        "updated_at": _iso(config.updated_at),
    }


def device_online_cache_key(device_id) -> str:
    return f"nuvvipay:device:online:{device_id}"


def device_is_online(device_id) -> bool:
    return bool(cache.get(device_online_cache_key(device_id)))


def serialize_device(device: NuvviPayDevice) -> dict:
    return {
        "id": str(device.id),
        "name": device.name or device.device_uid,
        "device_uid": device.device_uid,
        "platform": device.platform,
        "platform_label": device.platform_label,
        "app_version": device.app_version,
        "is_active": device.is_active,
        "is_online": bool(device.is_active and device_is_online(device.id)),
        "last_seen_at": _iso(device.last_seen_at),
        "last_sync_at": _iso(device.last_sync_at),
        "revoked_at": _iso(device.revoked_at),
        "created_at": _iso(device.created_at),
        "paired_by_name": device.paired_by.full_name if device.paired_by_id else "",
    }


def serialize_movement(movement: NuvviPayMovement, *, voice_id: str | None = None) -> dict:
    device_name = movement.device.name if movement.device_id and movement.device else ""
    resolved_voice = voice_id
    if resolved_voice is None:
        try:
            resolved_voice = resolve_voice(movement.company.nuvvipay_config.voice_id)
        except Exception:
            resolved_voice = DEFAULT_VOICE
    else:
        resolved_voice = resolve_voice(resolved_voice)
    voice_text = build_payment_announcement_text(
        amount_cop=movement.amount_cop,
        device_name=device_name,
        source=movement.source,
    )
    return {
        "id": str(movement.id),
        "client_event_id": movement.client_event_id,
        "source": movement.source,
        "source_label": movement.get_source_display(),
        "kind": movement.kind,
        "kind_label": movement.get_kind_display(),
        "amount_cop": movement.amount_cop,
        "sender_name": movement.sender_name,
        "title": movement.title,
        "body": movement.body,
        "raw_text": movement.raw_text,
        "received_at": _iso(movement.received_at),
        "created_at": _iso(movement.created_at),
        "confidence": round(float(movement.confidence or 0), 4),
        "rule": movement.rule,
        "reason": movement.reason,
        "device_id": str(movement.device_id) if movement.device_id else None,
        "device_name": device_name,
        "company_id": str(movement.company_id),
        "voice_id": resolved_voice,
        "voice_text": voice_text,
        "voice_url": f"/api/v1/nuvvipay/movements/{movement.id}/voice/",
        "voice_ttl_seconds": VOICE_CACHE_TTL_SECONDS,
    }


def _month_start():
    now = timezone.localtime()
    return timezone.make_aware(datetime(now.year, now.month, 1, 0, 0, 0))


def _resolve_plan_limit_value(sub, field: str):
    nuvvi_limits = (sub.limits_snapshot or {}).get("nuvvipay") or {}
    if field in nuvvi_limits and nuvvi_limits[field] is not None:
        return int(nuvvi_limits[field])
    plan = sub.plan if sub.plan_id else None
    value = getattr(plan, field, None) if plan else None
    return int(value) if value is not None else None


def _resolve_plan_feature(sub, snapshot_key: str, plan_field: str) -> bool:
    perms = sub.permissions_snapshot or {}
    if snapshot_key in perms:
        return bool(perms[snapshot_key])
    plan = sub.plan if sub.plan_id else None
    return bool(getattr(plan, plan_field, True)) if plan else True


def get_subscription_summary(company: Company) -> dict:
    """Evalúa el acceso y límites efectivos de NuvviPay para la empresa."""
    if not company.tenant_id:
        return {
            "exists": False,
            "id": None,
            "status": "",
            "status_label": "Sin suscripción",
            "plan_name": "",
            "plan_type": "",
            "is_nuvvipay_only": False,
            "billing_cycle": "",
            "current_period_start": None,
            "current_period_end": None,
            "is_active": False,
            "access_covered": False,
            "limits": {
                "max_devices": None,
                "max_notifications_per_month": None,
                "used_devices": 0,
                "used_notifications_month": 0,
            },
            "features": {
                "voice_alerts": True,
                "ios_shortcuts": True,
                "api_access": True,
            },
            "reason": "La empresa no tiene un tenant con suscripción asociada.",
        }
    sub = (
        Subscription.objects.select_related("plan", "bundle")
        .filter(tenant_id=company.tenant_id)
        .exclude(status=Subscription.Status.ARCHIVED)
        .order_by("-created_at")
        .first()
    )
    if not sub:
        return {
            "exists": False,
            "id": None,
            "status": "",
            "status_label": "Sin suscripción",
            "plan_name": "",
            "plan_type": "",
            "is_nuvvipay_only": False,
            "billing_cycle": "",
            "current_period_start": None,
            "current_period_end": None,
            "is_active": False,
            "access_covered": False,
            "limits": {
                "max_devices": None,
                "max_notifications_per_month": None,
                "used_devices": 0,
                "used_notifications_month": 0,
            },
            "features": {
                "voice_alerts": True,
                "ios_shortcuts": True,
                "api_access": True,
            },
            "reason": "La empresa aún no tiene una suscripción Nuvvi registrada.",
        }

    is_active = sub.status == Subscription.Status.ACTIVE
    reason = ""
    if not is_active:
        reason = f"La suscripción está en estado {STATUS_LABELS.get(sub.status, sub.status)}."

    plan_type = sub.plan.plan_type if sub.plan_id else ""
    is_nuvvipay_only = bool(not sub.bundle_id and plan_type == "nuvvipay")
    used_devices = NuvviPayDevice.objects.filter(company=company, is_active=True).count()
    used_notifications_month = NuvviPayMovement.objects.filter(
        company=company,
        received_at__gte=_month_start(),
    ).count()

    if is_nuvvipay_only:
        max_devices = _resolve_plan_limit_value(sub, "max_devices")
        max_notifications = _resolve_plan_limit_value(sub, "max_notifications_per_month")
        voice_alerts = _resolve_plan_feature(sub, "voice_alerts", "has_voice_alerts")
        ios_shortcuts = _resolve_plan_feature(sub, "ios_shortcuts", "has_ios_shortcuts")
        api_access = _resolve_plan_feature(sub, "api_access", "has_api_access")
    else:
        max_devices = None
        max_notifications = None
        voice_alerts = True
        ios_shortcuts = True
        api_access = True

    plan_name = (sub.plan_snapshot or {}).get("name") or (sub.plan.name if sub.plan_id else "")
    return {
        "exists": True,
        "id": sub.pk,
        "status": sub.status,
        "status_label": STATUS_LABELS.get(sub.status, sub.status),
        "plan_name": plan_name,
        "plan_type": plan_type,
        "is_nuvvipay_only": is_nuvvipay_only,
        "billing_cycle": sub.billing_cycle,
        "current_period_start": _iso(sub.current_period_start),
        "current_period_end": _iso(sub.current_period_end),
        "auto_renew": sub.auto_renew,
        "is_active": is_active,
        "access_covered": is_active,
        "limits": {
            "max_devices": max_devices,
            "max_notifications_per_month": max_notifications,
            "used_devices": used_devices,
            "used_notifications_month": used_notifications_month,
        },
        "features": {
            "voice_alerts": voice_alerts,
            "ios_shortcuts": ios_shortcuts,
            "api_access": api_access,
        },
        "reason": reason,
    }


def require_nuvvipay_feature(company: Company, feature: str) -> dict:
    summary = require_active_subscription(company)
    features = summary.get("features") or {}
    if not features.get(feature, True):
        labels = {
            "voice_alerts": "anuncios de voz neuronal",
            "ios_shortcuts": "conexión iPhone por Atajos",
            "api_access": "API, WSS y Webhooks",
        }
        raise NuvviPayError(
            "feature_not_included",
            f"Tu plan actual no incluye {labels.get(feature, feature)}. Actualiza tu plan NuvviPay para habilitarlo.",
            status_code=403,
            extra={"feature": feature, "subscription": summary},
        )
    return summary


def enforce_device_limit(company: Company, *, device_uid: str) -> None:
    """Impide registrar o reactivar un dispositivo adicional cuando se alcanzó el límite del plan."""
    summary = get_subscription_summary(company)
    limits = summary.get("limits") or {}
    max_devices = limits.get("max_devices")
    if max_devices is None:
        return
    already_active = NuvviPayDevice.objects.filter(
        company=company,
        device_uid=device_uid,
        is_active=True,
    ).exists()
    if already_active:
        return
    active_count = NuvviPayDevice.objects.filter(company=company, is_active=True).count()
    if active_count >= max_devices:
        raise NuvviPayError(
            "device_limit_reached",
            f"Alcanzaste el límite de {max_devices} {'dispositivo' if max_devices == 1 else 'dispositivos'} de tu plan NuvviPay. Desvincula uno o mejora tu plan.",
            status_code=403,
            extra={"max_devices": max_devices, "used_devices": active_count},
        )


def enforce_notification_limit(company: Company) -> None:
    """Impide registrar más notificaciones/pagos este mes cuando se alcanzó el tope del plan."""
    summary = get_subscription_summary(company)
    limits = summary.get("limits") or {}
    max_notifications = limits.get("max_notifications_per_month")
    if max_notifications is None:
        return
    used_month = NuvviPayMovement.objects.filter(
        company=company,
        received_at__gte=_month_start(),
    ).count()
    if used_month >= max_notifications:
        raise NuvviPayError(
            "notification_limit_reached",
            f"Alcanzaste el límite de {max_notifications} notificaciones mensuales de tu plan NuvviPay. Mejora tu plan para seguir recibiendo pagos.",
            status_code=403,
            extra={"max_notifications_per_month": max_notifications, "used_notifications_month": used_month},
        )


def require_active_subscription(company: Company) -> dict:
    summary = get_subscription_summary(company)
    if not summary["is_active"]:
        raise NuvviPayError(
            "subscription_required",
            "Tu suscripción Nuvvi debe estar activa para usar NuvviPay.",
            status_code=403,
            extra={"subscription": summary},
        )
    return summary


def get_authorized_company_options(user) -> list[dict]:
    items = []
    for company in authorized_companies(user):
        role, role_label = _role_info(user, company)
        summary = get_subscription_summary(company)
        items.append(
            {
                "id": str(company.id),
                "tenant_id": company.tenant_id,
                "legal_name": company.legal_name,
                "trade_name": company.trade_name,
                "nit": company.nit,
                "verification_digit": company.verification_digit,
                "role": role,
                "role_label": role_label,
                "subscription": summary,
                "has_active_subscription": summary["is_active"],
            }
        )
    return items


def create_pairing_code(company: Company, user) -> NuvviPayPairingCode:
    now = timezone.now()
    with transaction.atomic():
        # Un código nuevo invalida los códigos anteriores aún no usados de la empresa.
        NuvviPayPairingCode.objects.filter(
            company=company,
            used_at__isnull=True,
            expires_at__gt=now,
        ).update(expires_at=now)
        for _ in range(12):
            code = "".join(secrets.choice(PAIRING_ALPHABET) for _ in range(6))
            if not NuvviPayPairingCode.objects.filter(code=code).exists():
                return NuvviPayPairingCode.objects.create(
                    tenant=company.tenant,
                    company=company,
                    code=code,
                    created_by=user,
                    expires_at=now + timedelta(minutes=PAIRING_TTL_MINUTES),
                )
    raise NuvviPayError("pairing_code_error", "No se pudo generar el código de vinculación.", 500)


def serialize_pairing(pairing: NuvviPayPairingCode | None) -> dict | None:
    if not pairing:
        return None
    remaining = max(0, int((pairing.expires_at - timezone.now()).total_seconds()))
    return {
        "code": pairing.code,
        "expires_at": _iso(pairing.expires_at),
        "expires_in_seconds": remaining,
        "created_at": _iso(pairing.created_at),
    }


def get_active_pairing(company: Company) -> NuvviPayPairingCode | None:
    now = timezone.now()
    return (
        NuvviPayPairingCode.objects.filter(
            company=company,
            used_at__isnull=True,
            expires_at__gt=now,
        )
        .order_by("-created_at")
        .first()
    )


def claim_pairing_code(
    user,
    *,
    code: str,
    device_uid: str,
    name: str,
    platform: str,
    app_version: str,
):
    normalized_code = (code or "").strip().upper()
    if not normalized_code:
        raise NuvviPayError("invalid_pairing_code", "Ingresa el código de vinculación.", 400)
    pairing = (
        NuvviPayPairingCode.objects.select_related("company", "tenant")
        .filter(code=normalized_code)
        .first()
    )
    if not pairing:
        raise NuvviPayError("invalid_pairing_code", "El código de vinculación no es válido.", 400)
    company, tenant, _, _ = resolve_company_for_user(user, str(pairing.company_id))
    require_active_subscription(company)
    if pairing.used_at is not None:
        raise NuvviPayError("pairing_code_used", "Este código ya fue utilizado. Genera uno nuevo en NuvviPay.", 400)
    if pairing.expires_at <= timezone.now():
        raise NuvviPayError("pairing_code_expired", "El código expiró. Genera uno nuevo en NuvviPay.", 400)

    platform_value = platform if platform in NuvviPayDevice.Platform.values else NuvviPayDevice.Platform.UNKNOWN
    clean_uid = (device_uid or "").strip()[:120]
    if not clean_uid:
        raise NuvviPayError("invalid_device", "El identificador del dispositivo es requerido.", 400)
    clean_name = (name or "").strip()[:120] or ("Android · NuvviPay" if platform_value == "android" else "iPhone · NuvviPay")

    with transaction.atomic():
        locked = NuvviPayPairingCode.objects.select_for_update().get(pk=pairing.pk)
        if locked.used_at is not None:
            raise NuvviPayError("pairing_code_used", "Este código ya fue utilizado. Genera uno nuevo en NuvviPay.", 400)
        if locked.expires_at <= timezone.now():
            raise NuvviPayError("pairing_code_expired", "El código expiró. Genera uno nuevo en NuvviPay.", 400)
        locked.used_at = timezone.now()
        locked.used_by = user
        locked.save(update_fields=["used_at", "used_by"])

        enforce_device_limit(company, device_uid=clean_uid)
        device, _ = NuvviPayDevice.objects.select_for_update().get_or_create(
            company=company,
            device_uid=clean_uid,
            defaults={
                "tenant": tenant,
                "name": clean_name,
                "platform": platform_value,
                "app_version": (app_version or "").strip()[:40],
                "paired_by": user,
                "is_active": True,
            },
        )
        device.tenant = tenant
        device.name = clean_name
        device.platform = platform_value
        device.app_version = (app_version or "").strip()[:40]
        device.paired_by = user
        device.is_active = True
        device.revoked_at = None
        device.last_seen_at = timezone.now()
        device.save()

    broadcast_device_updated(device)
    return device, company, tenant, locked


def auto_link_device(
    user,
    company: Company,
    tenant,
    *,
    device_uid: str,
    name: str = "",
    platform: str = "android",
    app_version: str = "",
    emit_connected: bool = False,
) -> NuvviPayDevice | None:
    """Vincula o actualiza automáticamente el dispositivo al iniciar sesión.

    No requiere código: la identidad del usuario autenticado y la empresa
    resuelta determinan el vínculo. Reutiliza el registro por (empresa, uid)
    para no duplicar dispositivos entre inicios de sesión.
    """
    clean_uid = (device_uid or "").strip()[:120]
    if not clean_uid:
        return None
    platform_value = platform if platform in NuvviPayDevice.Platform.values else NuvviPayDevice.Platform.UNKNOWN
    fallback_name = {
        "android": "Android · NuvviPay",
        "ios": "iPhone · NuvviPay",
    }.get(platform_value, "Dispositivo · NuvviPay")
    clean_name = (name or "").strip()[:120] or fallback_name
    version = (app_version or "").strip()[:40]
    now = timezone.now()

    with transaction.atomic():
        enforce_device_limit(company, device_uid=clean_uid)
        device, _created = NuvviPayDevice.objects.select_for_update().get_or_create(
            company=company,
            device_uid=clean_uid,
            defaults={
                "tenant": tenant,
                "name": clean_name,
                "platform": platform_value,
                "app_version": version,
                "paired_by": user,
                "is_active": True,
                "last_seen_at": now,
            },
        )
        device.tenant = tenant
        device.name = clean_name
        device.platform = platform_value
        device.app_version = version
        if user is not None:
            device.paired_by = user
        device.is_active = True
        device.revoked_at = None
        device.save()

    mark_device_online(device)
    if emit_connected:
        broadcast_company(
            device.company_id,
            {"type": "nuvvipay.device.updated", "device": serialize_device(device)},
        )
        _dispatch_nuvvipay_webhook(device.company, "nuvvipay.device.connected", serialize_device(device))
    else:
        broadcast_device_updated(device)
    return device


SHORTCUT_TOKEN_PREFIX = "nvp_ios_"


def generate_shortcut_token(company: Company, user) -> tuple[NuvviPayConfig, str]:
    """Genera (o rota) el token de conexión iPhone por Atajos. Devuelve el token en claro una sola vez."""
    config = get_or_create_config(company)
    raw_token = f"{SHORTCUT_TOKEN_PREFIX}{secrets.token_urlsafe(24)}"
    now = timezone.now()
    config.shortcut_token_prefix = raw_token[:18]
    config.shortcut_token_last4 = raw_token[-4:]
    config.shortcut_token_hash = make_password(raw_token)
    config.shortcut_token_created_at = now
    config.shortcut_token_last_used_at = None
    config.updated_by = user
    config.save(
        update_fields=[
            "shortcut_token_prefix",
            "shortcut_token_last4",
            "shortcut_token_hash",
            "shortcut_token_created_at",
            "shortcut_token_last_used_at",
            "updated_by",
            "updated_at",
        ]
    )
    return config, raw_token


def revoke_shortcut_token(company: Company, user) -> NuvviPayConfig:
    config = get_or_create_config(company)
    config.shortcut_token_prefix = ""
    config.shortcut_token_last4 = ""
    config.shortcut_token_hash = ""
    config.shortcut_token_created_at = None
    config.shortcut_token_last_used_at = None
    config.updated_by = user
    config.save(
        update_fields=[
            "shortcut_token_prefix",
            "shortcut_token_last4",
            "shortcut_token_hash",
            "shortcut_token_created_at",
            "shortcut_token_last_used_at",
            "updated_by",
            "updated_at",
        ]
    )
    return config


def resolve_shortcut_token(raw_token: str) -> tuple[NuvviPayConfig | None, Company | None]:
    token = (raw_token or "").strip()
    if not token or not token.startswith(SHORTCUT_TOKEN_PREFIX):
        return None, None
    prefix = token[:18]
    configs = (
        NuvviPayConfig.objects.select_related("company", "company__tenant")
        .filter(shortcut_token_prefix=prefix)
        .exclude(shortcut_token_hash="")
    )
    for config in configs:
        if config.verify_shortcut_token(token):
            return config, config.company
    return None, None


def _ingest_device(
    company: Company,
    tenant,
    payload: dict,
    *,
    channel: str,
    identity: str,
    device_user=None,
    emit_connected: bool = False,
) -> NuvviPayDevice:
    platform = (payload.get("device_platform") or ("ios" if channel == "ios_shortcut" else "unknown")).lower()
    if platform not in NuvviPayDevice.Platform.values:
        platform = NuvviPayDevice.Platform.UNKNOWN
    device_name = str(payload.get("device_name") or "").strip()[:120]
    device_uid = str(payload.get("device_uid") or "").strip()[:120]
    if not device_uid:
        seed = f"{company.id}|{channel}|{identity}|{device_name or 'default'}"
        device_uid = f"auto-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:32]}"
    if not device_name:
        device_name = "iPhone · Atajos" if platform == "ios" else f"Plataforma externa · {identity[:60]}"
    device = auto_link_device(
        device_user,
        company,
        tenant,
        device_uid=device_uid,
        name=device_name,
        platform=platform,
        app_version=str(payload.get("app_version") or "").strip()[:40],
        emit_connected=emit_connected,
    )
    if device is None:
        raise NuvviPayError("invalid_device", "No se pudo identificar el dispositivo emisor.", 400)
    return device


def ingest_nuvvipay_event(
    company: Company,
    tenant,
    payload: dict,
    *,
    channel: str,
    identity: str,
    device_user=None,
) -> dict:
    """Procesa una señal de conexión o un evento de pago de Atajos/API externa.

    - type="connection": vincula el dispositivo y emite device.connected.
    - text (notificación/SMS): analiza con el parser y registra el ingreso.
    - amount_cop + source: acepta un evento ya estructurado por la plataforma.
    """
    event_type = payload.get("type") or "notification"
    device = _ingest_device(
        company,
        tenant,
        payload,
        channel=channel,
        identity=identity,
        device_user=device_user,
        emit_connected=event_type == "connection",
    )
    company_payload = {
        "id": str(company.id),
        "tenant_id": company.tenant_id,
        "legal_name": company.legal_name,
        "trade_name": company.trade_name,
        "nit": company.nit,
    }
    if event_type == "connection":
        return {
            "accepted": True,
            "event": "connection.ready",
            "connected": True,
            "company": company_payload,
            "device": serialize_device(device),
            "server_time": _iso(timezone.now()),
        }

    text = str(payload.get("text") or payload.get("body") or payload.get("title") or "").strip()
    source_input = str(payload.get("source") or "auto").strip().lower()
    amount_value = payload.get("amount_cop")
    parsed = None
    if text and (amount_value is None or source_input not in NuvviPayMovement.Source.values):
        parsed = parse_payment_text(
            text,
            source_hint=source_input,
            sender=str(payload.get("sender") or ""),
            title=str(payload.get("title") or ""),
        )
    source = source_input if source_input in NuvviPayMovement.Source.values else (
        parsed["source"] if parsed else "unknown"
    )
    amount = int(amount_value) if amount_value is not None else (parsed["amount_cop"] if parsed else None)
    is_payment = bool(
        source in NuvviPayMovement.Source.values
        and amount is not None
        and amount > 0
        and (parsed["is_payment"] if parsed else True)
    )
    detected = None
    if parsed:
        detected = {
            "source": parsed["source"],
            "source_label": parsed["source_label"],
            "direction": parsed["direction"],
            "amount_cop": parsed["amount_cop"],
            "sender_name": parsed["sender_name"],
            "confidence": parsed["confidence"],
            "reason": parsed["reason"],
        }
    if not is_payment:
        reason = parsed["reason"] if parsed else "No se pudo determinar un ingreso recibido con monto y plataforma."
        return {
            "accepted": True,
            "event": "ignored",
            "created": False,
            "duplicated": False,
            "ignored": True,
            "reason": reason,
            "detected": detected,
            "device": serialize_device(device),
        }

    sender_name = str(payload.get("sender_name") or (parsed["sender_name"] if parsed else "") or "").strip()[:160]
    title = str(payload.get("title") or (parsed["source_label"] if parsed else "") or "NuvviPay").strip()[:255]
    body = str(payload.get("body") or text or "")[:4000]
    raw_text = str(payload.get("raw_text") or text or body)[:8000]
    client_event_id = str(payload.get("client_event_id") or "").strip()[:120] or f"{channel}:{uuid.uuid4().hex}"
    kind = str(payload.get("kind") or "").strip()
    if kind not in NuvviPayMovement.Kind.values:
        kind = NuvviPayMovement.Kind.SMS if event_type == "sms" else NuvviPayMovement.Kind.NOTIFICATION
    confidence_value = payload.get("confidence")
    if confidence_value is None:
        confidence_value = parsed["confidence"] if parsed else 0.95
    movement_input = {
        "source": source,
        "kind": kind,
        "amount_cop": amount,
        "sender_name": sender_name,
        "title": title,
        "body": body,
        "raw_text": raw_text,
        "received_at": payload.get("received_at"),
        "confidence": confidence_value,
        "rule": str(payload.get("rule") or (parsed["rule"] if parsed else "structured"))[:255],
        "reason": str(
            payload.get("reason")
            or (parsed["reason"] if parsed else "Ingreso recibido desde integración externa.")
        )[:1000],
        "client_event_id": client_event_id,
    }
    movement, created = create_movement(company, tenant, device, movement_input)
    if created:
        broadcast_movement(movement)
    return {
        "accepted": True,
        "event": "movement.created" if created else "movement.duplicate",
        "created": created,
        "duplicated": not created,
        "ignored": False,
        "movement": serialize_movement(movement),
        "detected": detected,
        "device": serialize_device(device),
    }


def get_active_device(company: Company, device_id) -> NuvviPayDevice | None:
    if not device_id:
        return None
    try:
        parsed = uuid.UUID(str(device_id))
    except (ValueError, TypeError):
        return None
    return NuvviPayDevice.objects.filter(
        pk=parsed,
        company=company,
        is_active=True,
    ).first()


def revoke_device(company: Company, device_id) -> NuvviPayDevice:
    device = get_active_device(company, device_id)
    if not device:
        raise NuvviPayError("device_not_found", "El dispositivo no existe o ya fue desvinculado.", 404)
    device.is_active = False
    device.revoked_at = timezone.now()
    device.save(update_fields=["is_active", "revoked_at", "updated_at"])
    cache.delete(device_online_cache_key(device.id))
    broadcast_device_updated(device)
    broadcast_company(
        company.id,
        {
            "type": "nuvvipay.device.revoked",
            "device": serialize_device(device),
        },
    )
    return device


def mark_device_online(device: NuvviPayDevice) -> NuvviPayDevice:
    cache.set(device_online_cache_key(device.id), True, timeout=ONLINE_TTL_SECONDS)
    now = timezone.now()
    NuvviPayDevice.objects.filter(pk=device.pk).update(last_seen_at=now, updated_at=now)
    device.last_seen_at = now
    return device


def mark_device_seen(device: NuvviPayDevice, *, sync: bool = False) -> None:
    cache.set(device_online_cache_key(device.id), True, timeout=ONLINE_TTL_SECONDS)
    now = timezone.now()
    fields = {"last_seen_at": now, "updated_at": now}
    if sync:
        fields["last_sync_at"] = now
    NuvviPayDevice.objects.filter(pk=device.pk).update(**fields)
    device.last_seen_at = now
    if sync:
        device.last_sync_at = now


def mark_device_offline(device: NuvviPayDevice | None) -> NuvviPayDevice | None:
    if not device:
        return None
    cache.delete(device_online_cache_key(device.id))
    fresh = NuvviPayDevice.objects.filter(pk=device.pk).first()
    return fresh or device


def update_config(company: Company, data: dict, user) -> NuvviPayConfig:
    config = get_or_create_config(company)
    allowed = ("is_active", "capture_notifications", "capture_sms", "local_alerts_enabled")
    for field in allowed:
        if field in data:
            config.__setattr__(field, bool(data[field]))
    if "voice_id" in data:
        config.voice_id = resolve_voice(data["voice_id"])
    config.updated_by = user
    config.save()
    payload = serialize_config(config)
    broadcast_company(
        company.id,
        {"type": "nuvvipay.config.updated", "config": payload},
    )
    _dispatch_nuvvipay_webhook(company, "nuvvipay.config.updated", payload)
    return config


def movement_stats(company: Company) -> dict:
    now = timezone.localtime()
    start_today = timezone.make_aware(datetime.combine(now.date(), time.min))
    base = NuvviPayMovement.objects.filter(company=company)
    today = base.filter(received_at__gte=start_today)
    today_agg = today.aggregate(total=Sum("amount_cop"), count=Count("id"))
    total_agg = base.aggregate(total=Sum("amount_cop"), count=Count("id"))
    by_source = {
        row["source"]: {"count": row["count"], "total": int(row["total"] or 0)}
        for row in today.values("source").annotate(count=Count("id"), total=Sum("amount_cop"))
    }
    devices = list(NuvviPayDevice.objects.filter(company=company, is_active=True))
    online = sum(1 for device in devices if device_is_online(device.id))
    return {
        "today_count": int(today_agg["count"] or 0),
        "today_total": int(today_agg["total"] or 0),
        "nequi_today_count": int(by_source.get("nequi", {}).get("count", 0)),
        "nequi_today_total": int(by_source.get("nequi", {}).get("total", 0)),
        "daviplata_today_count": int(by_source.get("daviplata", {}).get("count", 0)),
        "daviplata_today_total": int(by_source.get("daviplata", {}).get("total", 0)),
        "bancolombia_today_count": int(by_source.get("bancolombia", {}).get("count", 0)),
        "bancolombia_today_total": int(by_source.get("bancolombia", {}).get("total", 0)),
        "total_count": int(total_agg["count"] or 0),
        "total_amount": int(total_agg["total"] or 0),
        "active_devices": len(devices),
        "online_devices": online,
    }


def _normalize_received_at(value):
    if value is None or value == "":
        return timezone.now()
    if isinstance(value, datetime):
        dt = value
    else:
        from django.utils.dateparse import parse_datetime

        dt = parse_datetime(str(value).strip())
        if dt is None:
            raise NuvviPayError("validation_error", "received_at no tiene un formato ISO-8601 válido.", 400)
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def create_movement(company: Company, tenant, device: NuvviPayDevice, validated_data: dict):
    """Crea un movimiento de forma idempotente por dispositivo + client_event_id."""
    fresh_device = NuvviPayDevice.objects.filter(
        pk=device.pk if device else None,
        company=company,
        is_active=True,
    ).first()
    if not fresh_device:
        code = "device_revoked" if device and not device.is_active else "device_not_linked"
        raise NuvviPayError(
            code,
            "Este dispositivo no está vinculado o fue desvinculado de NuvviPay.",
            403,
        )
    device = fresh_device
    client_event_id = str(validated_data.get("client_event_id") or "").strip()[:120]
    if not client_event_id:
        raise NuvviPayError("validation_error", "client_event_id es requerido.", 400)
    idempotency_key = hashlib.sha256(
        f"{company.id}|{device.id}|{client_event_id}".encode("utf-8"),
    ).hexdigest()
    existing = NuvviPayMovement.objects.select_related("device").filter(idempotency_key=idempotency_key).first()
    if existing:
        return existing, False

    enforce_notification_limit(company)

    received_at = _normalize_received_at(validated_data.get("received_at"))
    payload = {
        "tenant": tenant,
        "company": company,
        "device": device,
        "idempotency_key": idempotency_key,
        "client_event_id": client_event_id,
        "source": validated_data["source"],
        "kind": validated_data.get("kind") or NuvviPayMovement.Kind.NOTIFICATION,
        "amount_cop": int(validated_data["amount_cop"]),
        "sender_name": str(validated_data.get("sender_name") or "").strip()[:160],
        "title": str(validated_data.get("title") or "").strip()[:255],
        "body": str(validated_data.get("body") or "")[:4000],
        "raw_text": str(validated_data.get("raw_text") or "")[:8000],
        "received_at": received_at,
        "confidence": max(0.0, min(1.0, float(validated_data.get("confidence") or 0))),
        "rule": str(validated_data.get("rule") or "").strip()[:255],
        "reason": str(validated_data.get("reason") or "")[:1000],
    }
    try:
        with transaction.atomic():
            movement = NuvviPayMovement.objects.create(**payload)
            mark_device_seen(device, sync=True)
    except IntegrityError:
        movement = NuvviPayMovement.objects.select_related("device").filter(idempotency_key=idempotency_key).first()
        if movement:
            return movement, False
        raise
    return movement, True


def broadcast_company(company_id, event: dict) -> None:
    try:
        layer = get_channel_layer()
        if layer is None:
            return
        async_to_sync(layer.group_send)(company_group_name(company_id), event)
    except Exception as exc:  # El broadcast nunca debe tumbar la petición HTTP.
        logger.warning("NUVVIPAY: no se pudo emitir evento WebSocket: %s", exc)


def _dispatch_nuvvipay_webhook(company, event_type: str, data: dict, *, event_id: str | None = None) -> None:
    """Emite webhooks salientes de NuvviPay sin tumbar la operación principal."""
    try:
        from apps.api_keys.webhook_service import dispatch_webhook_event

        dispatch_webhook_event(company, event_type, data, event_id=event_id)
    except Exception as exc:
        logger.warning("NUVVIPAY: no se pudo emitir webhook %s: %s", event_type, exc)


def broadcast_movement(movement: NuvviPayMovement) -> None:
    broadcast_company(
        movement.company_id,
        {
            "type": "nuvvipay.movement.created",
            "movement": serialize_movement(movement),
        },
    )
    _dispatch_nuvvipay_webhook(
        movement.company,
        "nuvvipay.movement.created",
        serialize_movement(movement),
        event_id=str(movement.id),
    )


def broadcast_device_updated(device: NuvviPayDevice) -> None:
    broadcast_company(
        device.company_id,
        {
            "type": "nuvvipay.device.updated",
            "device": serialize_device(device),
        },
    )
    _dispatch_nuvvipay_webhook(device.company, "nuvvipay.device.updated", serialize_device(device))


def build_context_payload(user, company_id=None) -> dict:
    company, tenant, role, role_label = resolve_company_for_user(user, company_id)
    summary = get_subscription_summary(company)
    config = get_or_create_config(company)
    payload = {
        "company": {
            "id": str(company.id),
            "tenant_id": company.tenant_id,
            "legal_name": company.legal_name,
            "trade_name": company.trade_name,
            "nit": company.nit,
            "verification_digit": company.verification_digit,
            "role": role,
            "role_label": role_label,
        },
        "subscription": summary,
        "subscription_active": summary["is_active"],
        "config": serialize_config(config),
        "devices": [],
        "active_pairing": None,
        "stats": {
            "today_count": 0,
            "today_total": 0,
            "nequi_today_count": 0,
            "nequi_today_total": 0,
            "daviplata_today_count": 0,
            "daviplata_today_total": 0,
            "bancolombia_today_count": 0,
            "bancolombia_today_total": 0,
            "total_count": 0,
            "total_amount": 0,
            "active_devices": 0,
            "online_devices": 0,
        },
        "server_time": _iso(timezone.now()),
        "websocket_path": "/ws/nuvvipay/",
        "voices": VOICE_CATALOG,
        "default_voice": DEFAULT_VOICE,
    }
    if summary["is_active"]:
        devices = list(
            NuvviPayDevice.objects.select_related("paired_by")
            .filter(company=company, is_active=True)
            .order_by("-created_at"),
        )
        payload["devices"] = [serialize_device(device) for device in devices]
        payload["active_pairing"] = serialize_pairing(get_active_pairing(company))
        payload["stats"] = movement_stats(company)
    return payload


def authenticate_ws_token(raw_token: str | None):
    if not raw_token:
        return None
    token = raw_token.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    try:
        jwt_auth = JWTAuthentication()
        validated = jwt_auth.get_validated_token(token)
        user = jwt_auth.get_user(validated)
        if user and user.is_active:
            return user
    except Exception:
        return None
    return None


def authenticate_ws_api_key(public_key: str | None, secret_key: str | None):
    """Autentica una conexión WebSocket externa usando API Key Public + Secret."""
    pub = (public_key or "").strip()
    sec = (secret_key or "").strip()
    if not pub or not sec:
        return None
    from apps.api_keys.models import ApiKey

    api_key = (
        ApiKey.objects.select_related("company", "tenant")
        .filter(public_key=pub)
        .first()
    )
    if not api_key or not api_key.verify_secret(sec):
        return None
    company = api_key.company
    if not company or company.archived_at or company.local_status != Company.LOCAL_ACTIVE:
        return None
    ApiKey.objects.filter(pk=api_key.pk).update(last_used_at=timezone.now())
    return api_key, company, api_key.tenant


def resolve_ws_api_key_context(company: Company, tenant, api_key) -> dict:
    summary = require_nuvvipay_feature(company, "api_access")
    config = get_or_create_config(company)
    return {
        "company": company,
        "tenant": tenant,
        "role": "api_key",
        "role_label": f"API Key · {api_key.name}",
        "subscription": summary,
        "device": None,
        "config": config,
    }


def resolve_ws_context(user, company_id=None, device_id=None) -> dict:
    company, tenant, role, role_label = resolve_company_for_user(user, company_id)
    summary = get_subscription_summary(company)
    if not summary["is_active"]:
        raise NuvviPayError(
            "subscription_required",
            "Tu suscripción Nuvvi debe estar activa para conectarte a NuvviPay.",
            403,
            {"subscription": summary},
        )
    device = None
    if device_id:
        device = get_active_device(company, device_id)
        if not device:
            raise NuvviPayError(
                "device_not_linked",
                "El dispositivo no está vinculado o fue desvinculado.",
                403,
            )
    config = get_or_create_config(company)
    return {
        "company": company,
        "tenant": tenant,
        "role": role,
        "role_label": role_label,
        "subscription": summary,
        "device": device,
        "config": config,
    }
