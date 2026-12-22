from __future__ import annotations

import json
from collections.abc import Mapping

from urllib.parse import quote

from django.contrib.auth import authenticate
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.db.models import Q
from django.http import HttpResponse, QueryDict
from django.urls import reverse
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import ParseError, UnsupportedMediaType
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.login_view import LoginRateLimiter
from apps.accounts.serializers import DetailResponseSerializer
from apps.audit.models import AuditLog
from apps.audit.services import write_audit_log
from apps.tenants.models import TenantUser

from .models import NuvviPayDevice, NuvviPayMovement
from .parsing import normalize, normalize_source_hint
from .voice import (
    DEFAULT_VOICE,
    VOICE_CACHE_TTL_SECONDS,
    VOICE_CATALOG,
    VoiceSynthesisError,
    build_payment_announcement_text,
    resolve_voice,
    synthesize_speech_mp3,
)
from .serializers import (
    NuvviPayConfigUpdateSerializer,
    NuvviPayDeviceRegisterSerializer,
    NuvviPayIngestSerializer,
    NuvviPayLoginSerializer,
    NuvviPayMovementInputSerializer,
    NuvviPayPairingClaimSerializer,
)
from .services import (
    NuvviPayError,
    auto_link_device,
    broadcast_movement,
    build_context_payload,
    claim_pairing_code,
    create_movement,
    create_pairing_code,
    generate_shortcut_token,
    get_active_device,
    get_authorized_company_options,
    get_or_create_config,
    get_subscription_summary,
    ingest_nuvvipay_event,
    require_active_subscription,
    require_nuvvipay_feature,
    resolve_company_for_user,
    resolve_shortcut_token,
    revoke_device,
    revoke_shortcut_token,
    serialize_config,
    serialize_device,
    serialize_movement,
    serialize_pairing,
    update_config,
)


class NuvviPayBaseView(APIView):
    permission_classes = [IsAuthenticated]

    def handle_exception(self, exc):
        if isinstance(exc, NuvviPayError):
            return Response(exc.as_dict(), status=exc.status_code)
        return super().handle_exception(exc)

    def resolve_company(self, request, *, require_active=True):
        company_id = (
            request.query_params.get("company_id")
            or (request.data.get("company_id") if hasattr(request.data, "get") else None)
            or request.META.get("HTTP_X_COMPANY_ID")
        )
        company, tenant, role, role_label = resolve_company_for_user(request.user, company_id)
        summary = require_active_subscription(company) if require_active else get_subscription_summary(company)
        return company, tenant, role, role_label, summary


class NuvviPayContextView(NuvviPayBaseView):
    @extend_schema(responses={200: dict, 403: DetailResponseSerializer})
    def get(self, request):
        company_id = request.query_params.get("company_id") or request.META.get("HTTP_X_COMPANY_ID")
        return Response(build_context_payload(request.user, company_id))


class NuvviPayConfigView(NuvviPayBaseView):
    @extend_schema(responses={200: dict})
    def get(self, request):
        company, _tenant, _role, _label, _summary = self.resolve_company(request, require_active=True)
        return Response(serialize_config(get_or_create_config(company)))

    @extend_schema(request=NuvviPayConfigUpdateSerializer, responses={200: dict})
    def patch(self, request):
        company, tenant, _role, _label, _summary = self.resolve_company(request, require_active=True)
        serializer = NuvviPayConfigUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        config = update_config(company, serializer.validated_data, request.user)
        write_audit_log(
            request=request,
            actor=request.user,
            tenant=tenant,
            action="nuvvipay_config_actualizada",
            entity="nuvvipay.config",
            entity_id=company.id,
            message="Configuración de NuvviPay actualizada.",
            metadata={"company_id": str(company.id), "changes": serializer.validated_data},
        )
        return Response(serialize_config(config))


class NuvviPayPairingCreateView(NuvviPayBaseView):
    @extend_schema(request=None, responses={201: dict})
    def post(self, request):
        company, tenant, _role, _label, _summary = self.resolve_company(request, require_active=True)
        pairing = create_pairing_code(company, request.user)
        write_audit_log(
            request=request,
            actor=request.user,
            tenant=tenant,
            action="nuvvipay_codigo_vinculacion",
            entity="nuvvipay.pairing",
            entity_id=company.id,
            message="Código de vinculación NuvviPay generado.",
            metadata={"company_id": str(company.id), "expires_at": pairing.expires_at.isoformat()},
        )
        return Response(serialize_pairing(pairing), status=status.HTTP_201_CREATED)


class NuvviPayDeviceListView(NuvviPayBaseView):
    def get(self, request):
        company, _tenant, _role, _label, _summary = self.resolve_company(request, require_active=True)
        devices = (
            NuvviPayDevice.objects.select_related("paired_by")
            .filter(company=company, is_active=True)
            .order_by("-created_at")
        )
        return Response({"results": [serialize_device(device) for device in devices]})


class NuvviPayDeviceRevokeView(NuvviPayBaseView):
    def post(self, request, device_id):
        company, tenant, _role, _label, _summary = self.resolve_company(request, require_active=True)
        device = revoke_device(company, device_id)
        write_audit_log(
            request=request,
            actor=request.user,
            tenant=tenant,
            action="nuvvipay_dispositivo_desvinculado",
            entity="nuvvipay.device",
            entity_id=device.id,
            message="Dispositivo desvinculado de NuvviPay.",
            metadata={"company_id": str(company.id), "device_id": str(device.id)},
        )
        return Response(serialize_device(device))


class NuvviPayMovementListCreateView(NuvviPayBaseView):
    @extend_schema(responses={200: dict})
    def get(self, request):
        company, _tenant, _role, _label, _summary = self.resolve_company(request, require_active=True)
        queryset = NuvviPayMovement.objects.select_related("device", "company__nuvvipay_config").filter(company=company)
        source = (request.query_params.get("source") or "").strip().lower()
        kind = (request.query_params.get("kind") or "").strip().lower()
        device_id = (request.query_params.get("device_id") or "").strip()
        search = (request.query_params.get("search") or "").strip()
        date_from = (request.query_params.get("date_from") or "").strip()
        date_to = (request.query_params.get("date_to") or "").strip()
        if source in NuvviPayMovement.Source.values:
            queryset = queryset.filter(source=source)
        if kind in NuvviPayMovement.Kind.values:
            queryset = queryset.filter(kind=kind)
        if device_id:
            queryset = queryset.filter(device_id=device_id)
        if search:
            query = (
                Q(sender_name__icontains=search)
                | Q(title__icontains=search)
                | Q(body__icontains=search)
                | Q(raw_text__icontains=search)
                | Q(reason__icontains=search)
                | Q(rule__icontains=search)
                | Q(device__name__icontains=search)
            )
            if search.isdigit():
                query |= Q(amount_cop=int(search))
            queryset = queryset.filter(query)
        if date_from:
            try:
                queryset = queryset.filter(received_at__date__gte=date_from)
            except Exception:
                pass
        if date_to:
            try:
                queryset = queryset.filter(received_at__date__lte=date_to)
            except Exception:
                pass
        queryset = queryset.order_by("-received_at", "-created_at")

        try:
            page_size = int(request.query_params.get("page_size") or 50)
        except (TypeError, ValueError):
            page_size = 50
        page_size = max(1, min(page_size, 200))
        paginator = Paginator(queryset, page_size)
        page_number = request.query_params.get("page") or 1
        try:
            page = paginator.page(page_number)
        except PageNotAnInteger:
            page = paginator.page(1)
        except EmptyPage:
            page = paginator.page(paginator.num_pages)

        return Response(
            {
                "count": paginator.count,
                "page": page.number,
                "page_size": page_size,
                "total_pages": paginator.num_pages,
                "has_next": page.has_next(),
                "has_previous": page.has_previous(),
                "results": [serialize_movement(item) for item in page.object_list],
            },
        )

    @extend_schema(request=NuvviPayMovementInputSerializer, responses={201: dict, 200: dict})
    def post(self, request):
        company, tenant, _role, _label, _summary = self.resolve_company(request, require_active=True)
        serializer = NuvviPayMovementInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        device_id = serializer.validated_data.get("device_id")
        if not device_id:
            raise NuvviPayError("device_not_linked", "Debes indicar el dispositivo vinculado que reporta el movimiento.", 400)
        device = get_active_device(company, device_id)
        if not device:
            raise NuvviPayError("device_not_linked", "El dispositivo no está vinculado o fue desvinculado.", 403)
        movement, created = create_movement(company, tenant, device, serializer.validated_data)
        if created:
            broadcast_movement(movement)
        return Response(
            {
                "created": created,
                "duplicated": not created,
                "movement": serialize_movement(movement),
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class NuvviPayAppLoginView(APIView):
    """Login de la app móvil: exige suscripción activa antes de entregar tokens."""

    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(request=NuvviPayLoginSerializer, responses={200: dict, 401: DetailResponseSerializer})
    def post(self, request):
        credential = str(request.data.get("email") or "").strip()
        password = str(request.data.get("password") or "")
        client_ip = self._client_ip(request)
        if not credential or not password:
            return Response(
                {"detail": "Correo o usuario y contraseña son requeridos."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        limiter = LoginRateLimiter(request, credential)
        if limiter.is_blocked():
            remaining = limiter.get_remaining_lockout()
            return Response(
                {
                    "detail": "Demasiados intentos. Intenta de nuevo más tarde.",
                    "retry_after_seconds": remaining,
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        limiter.increment()
        user = authenticate(request, username=credential, password=password)
        if user is None or not user.is_active:
            write_audit_log(
                request=request,
                action="nuvvipay_login_fallido",
                entity="nuvvipay.auth",
                status=AuditLog.STATUS_ERROR,
                message="Intento de inicio de sesión fallido en NuvviPay.",
                metadata={"credential": credential},
            )
            return Response(
                {"detail": "Usuario o contraseña incorrecto."},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        limiter.reset()

        companies = get_authorized_company_options(user)
        active_companies = [item for item in companies if item["has_active_subscription"]]
        if not active_companies:
            fallback_subscription = companies[0]["subscription"] if companies else get_subscription_summary(
                type("CompanyStub", (), {"tenant_id": None})(),
            )
            write_audit_log(
                request=request,
                actor=user,
                action="nuvvipay_login_suscripcion_requerida",
                entity="nuvvipay.auth",
                status=AuditLog.STATUS_WARNING,
                message="Inicio de sesión bloqueado en NuvviPay por suscripción inactiva.",
                metadata={"credential": credential},
            )
            return Response(
                {
                    "code": "subscription_required",
                    "detail": "Tu suscripción Nuvvi debe estar activa para iniciar sesión en NuvviPay.",
                    "subscription": fallback_subscription,
                    "companies": companies,
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        requested_company_id = str(request.data.get("company_id") or "").strip()
        selected = None
        if requested_company_id:
            selected = next((item for item in companies if item["id"] == requested_company_id), None)
            if selected is None:
                return Response(
                    {"detail": "No tienes autorización para acceder a esta empresa."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            if not selected["has_active_subscription"]:
                return Response(
                    {
                        "code": "subscription_required",
                        "detail": "La suscripción de esta empresa no está activa.",
                        "subscription": selected["subscription"],
                        "companies": companies,
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )
        else:
            selected = active_companies[0]

        company = next((item for item in authorized_companies_for_login(user) if str(item.id) == selected["id"]), None)
        if company is None:
            return Response(
                {"detail": "No tienes autorización para acceder a esta empresa."},
                status=status.HTTP_403_FORBIDDEN,
            )

        user.last_login = timezone.now()
        user.save(update_fields=["last_login", "updated_at"])
        refresh = RefreshToken.for_user(user)
        config = serialize_config(get_or_create_config(company))
        device = auto_link_device(
            user,
            company,
            company.tenant,
            device_uid=str(request.data.get("device_uid") or ""),
            name=str(request.data.get("name") or ""),
            platform=str(request.data.get("platform") or "android"),
            app_version=str(request.data.get("app_version") or ""),
        )
        write_audit_log(
            request=request,
            actor=user,
            tenant=company.tenant,
            action="nuvvipay_login_exitoso",
            entity="nuvvipay.auth",
            entity_id=company.id,
            status=AuditLog.STATUS_SUCCESS,
            message="Inicio de sesión exitoso en NuvviPay móvil.",
            metadata={
                "credential": credential,
                "company_id": str(company.id),
                "ip": client_ip,
                "device_id": str(device.id) if device else None,
            },
        )
        if device:
            write_audit_log(
                request=request,
                actor=user,
                tenant=company.tenant,
                action="nuvvipay_dispositivo_vinculado_automatico",
                entity="nuvvipay.device",
                entity_id=device.id,
                message="Dispositivo vinculado automáticamente a NuvviPay.",
                metadata={
                    "company_id": str(company.id),
                    "device_id": str(device.id),
                    "platform": device.platform,
                    "device_name": device.name,
                },
            )
        return Response(
            {
                "access": str(refresh.access_token),
                "refresh": str(refresh),
                "user": {
                    "id": user.id,
                    "email": user.email,
                    "full_name": user.full_name,
                    "first_name": user.first_name,
                    "last_name": user.last_name,
                },
                "companies": companies,
                "active_company": selected,
                "subscription": selected["subscription"],
                "subscription_active": True,
                "config": config,
                "device": serialize_device(device) if device else None,
                "device_id": str(device.id) if device else None,
                "device_name": device.name if device else "",
                "websocket_path": "/ws/nuvvipay/",
            },
        )

    def _client_ip(self, request) -> str:
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return request.META.get("REMOTE_ADDR", "0.0.0.0")


def authorized_companies_for_login(user):
    from apps.tenants.portal_access import authorized_companies

    return authorized_companies(user)


def _iso_value(value):
    return value.isoformat() if value else None


def _shortcut_status_payload(request, company, config) -> dict:
    ingest_url = request.build_absolute_uri(reverse("nuvvipay-shortcuts-ingest"))
    devices = list(
        NuvviPayDevice.objects.filter(
            company=company,
            platform=NuvviPayDevice.Platform.IOS,
            is_active=True,
        ).order_by("-last_seen_at", "-created_at")
    )
    serialized_devices = [serialize_device(device) for device in devices]
    return {
        "configured": config.has_shortcut_token,
        "token_prefix": config.shortcut_token_prefix if config.has_shortcut_token else "",
        "token_last4": config.shortcut_token_last4 if config.has_shortcut_token else "",
        "token_masked": config.masked_shortcut_token,
        "created_at": _iso_value(config.shortcut_token_created_at),
        "last_used_at": _iso_value(config.shortcut_token_last_used_at),
        "ingest_url": ingest_url,
        "connected": any(device["is_online"] for device in serialized_devices),
        "ios_devices": serialized_devices,
        "supported_sources": [
            {"code": "nequi", "label": "Nequi"},
            {"code": "daviplata", "label": "Daviplata"},
            {"code": "bancolombia", "label": "Bancolombia"},
        ],
    }


class NuvviPayShortcutTokenView(NuvviPayBaseView):
    """Estado, generación/rotación y revocación del token de conexión iPhone por Atajos."""

    def get(self, request):
        company, _tenant, _role, _label, _summary = self.resolve_company(request, require_active=True)
        config = get_or_create_config(company)
        return Response(_shortcut_status_payload(request, company, config))

    def post(self, request):
        company, tenant, role, _label, _summary = self.resolve_company(request, require_active=True)
        require_nuvvipay_feature(company, "ios_shortcuts")
        if role not in (TenantUser.Role.OWNER, TenantUser.Role.ADMIN):
            raise NuvviPayError(
                "forbidden",
                "Solo el propietario o administrador puede gestionar la conexión iPhone.",
                403,
            )
        config, raw_token = generate_shortcut_token(company, request.user)
        write_audit_log(
            request=request,
            actor=request.user,
            tenant=tenant,
            action="nuvvipay_token_ios_generado",
            entity="nuvvipay.config",
            entity_id=company.id,
            message="Token de conexión iPhone por Atajos generado.",
            metadata={
                "company_id": str(company.id),
                "token_prefix": config.shortcut_token_prefix,
                "token_last4": config.shortcut_token_last4,
            },
        )
        payload = _shortcut_status_payload(request, company, config)
        device_query = quote("iPhone Caja", safe="")
        base_webhook = f"{payload['ingest_url']}?token={raw_token}"
        payload["token"] = raw_token
        payload["webhook_url"] = base_webhook
        payload["connection_webhook_url"] = f"{base_webhook}&type=connection&device_name={device_query}"
        payload["unified_notification_webhook_url"] = f"{base_webhook}&type=notification&source=auto&device_name={device_query}"
        payload["notification_webhook_urls"] = {
            "nequi": f"{base_webhook}&type=notification&source=nequi&device_name={device_query}",
            "daviplata": f"{base_webhook}&type=notification&source=daviplata&device_name={device_query}",
            "bancolombia": f"{base_webhook}&type=notification&source=bancolombia&device_name={device_query}",
        }
        payload["sms_webhook_url"] = f"{base_webhook}&type=sms&source=auto&device_name={device_query}"
        payload["header_name"] = "X-NuvviPay-Key"
        payload["sample_connection"] = {
            "type": "connection",
            "device_name": "iPhone del negocio",
            "device_platform": "ios",
            "app_version": "Atajos iOS",
        }
        payload["sample_notification"] = {
            "type": "notification",
            "device_name": "iPhone del negocio",
            "text": "Nequi: Recibiste $50.000 de Juan Pérez",
        }
        return Response(payload)

    def delete(self, request):
        company, tenant, role, _label, _summary = self.resolve_company(request, require_active=True)
        if role not in (TenantUser.Role.OWNER, TenantUser.Role.ADMIN):
            raise NuvviPayError(
                "forbidden",
                "Solo el propietario o administrador puede gestionar la conexión iPhone.",
                403,
            )
        config = revoke_shortcut_token(company, request.user)
        write_audit_log(
            request=request,
            actor=request.user,
            tenant=tenant,
            action="nuvvipay_token_ios_revocado",
            entity="nuvvipay.config",
            entity_id=company.id,
            message="Token de conexión iPhone por Atajos revocado.",
            metadata={"company_id": str(company.id)},
        )
        return Response(_shortcut_status_payload(request, company, config))


_SHORTCUT_QUOTE_CHARS = "\"'“”‘’"
_SHORTCUT_ENUM_FIELDS = frozenset({"type", "source", "kind", "device_platform"})
_SHORTCUT_TYPE_ALIASES = {
    "notificacion": "notification",
    "notif": "notification",
    "push": "notification",
    "alerta": "notification",
    "conexion": "connection",
    "conectar": "connection",
    "connect": "connection",
    "ping": "connection",
    "mensaje": "sms",
    "mensajes": "sms",
    "texto": "sms",
    "text": "sms",
    "message": "sms",
    "evento": "event",
    "pago": "event",
    "payment": "event",
}
_SHORTCUT_APP_KEYS = ("app", "app_name", "bundle_id")
_SHORTCUT_QUERY_META_FIELDS = (
    "type",
    "source",
    "kind",
    "device_name",
    "device_uid",
    "device_platform",
    "app_version",
)
_SHORTCUT_PLAIN_TEXT_TYPES = ("text/", "application/octet-stream")


def _normalize_shortcut_type(value: object) -> object:
    if not isinstance(value, str):
        return value
    cleaned = normalize(value.strip().strip(_SHORTCUT_QUOTE_CHARS).strip())
    return _SHORTCUT_TYPE_ALIASES.get(cleaned, cleaned)


def _normalize_shortcut_source(value: object) -> str:
    if isinstance(value, Mapping):
        value = value.get("name") or value.get("label") or value.get("bundle_id") or value.get("id") or ""
    return normalize_source_hint(str(value or "").strip().strip(_SHORTCUT_QUOTE_CHARS).strip())


def _is_plain_text_content_type(content_type: str) -> bool:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    return not ct or any(ct.startswith(prefix) for prefix in _SHORTCUT_PLAIN_TEXT_TYPES)


def _normalize_shortcut_key(raw_key: object) -> str:
    cleaned = str(raw_key or "").strip().strip(_SHORTCUT_QUOTE_CHARS).strip()
    return cleaned.lower().replace("-", "_").replace(" ", "_")


def _clean_shortcut_enum(value: object) -> object:
    if not isinstance(value, str):
        return value
    return value.strip().strip(_SHORTCUT_QUOTE_CHARS).strip().lower()


def _parse_json_object(raw_value: bytes | str) -> dict | None:
    if not raw_value:
        return None
    try:
        decoded = json.loads(raw_value)
    except (TypeError, ValueError, UnicodeDecodeError):
        return None
    return decoded if isinstance(decoded, dict) else None


def _read_shortcut_raw_payload(request) -> dict | None:
    """Lee el cuerpo de Atajos aceptando JSON, JSON en text/plain o texto plano directo."""
    raw_data = None
    body_parse_error: Exception | None = None
    try:
        raw_data = request.data
    except (UnsupportedMediaType, ParseError) as exc:
        body_parse_error = exc

    if isinstance(raw_data, QueryDict):
        return raw_data.dict()
    if isinstance(raw_data, Mapping):
        return dict(raw_data)
    if isinstance(raw_data, str):
        stripped = raw_data.strip()
        parsed = _parse_json_object(stripped)
        if parsed is not None:
            return parsed
        if stripped and _is_plain_text_content_type(getattr(request, "content_type", "")):
            return {"text": stripped}

    raw_body = b""
    try:
        raw_body = request._request.body
    except Exception:
        raw_body = b""
    if raw_body:
        text_body = raw_body.decode("utf-8", errors="ignore").strip()
        parsed = _parse_json_object(text_body)
        if parsed is not None:
            return parsed
        # Permite enviar directamente «Notificación → Cuerpo» o «Entrada de atajo»
        # como cuerpo plano (Solicitar cuerpo → Archivo) sin armar un JSON manual.
        if text_body and _is_plain_text_content_type(getattr(request, "content_type", "")):
            return {"text": text_body}
        if body_parse_error is not None:
            raise body_parse_error
    elif isinstance(body_parse_error, UnsupportedMediaType):
        return {}
    elif body_parse_error is not None:
        raise body_parse_error
    return {}


def _normalize_shortcut_payload(request, raw_payload: dict | None) -> tuple[dict, list[str]]:
    """Normaliza claves/valores enviados por Atajos iOS (mayúsculas, espacios, comillas y null)."""
    normalized: dict = {}
    received_keys: list[str] = []
    for raw_key, raw_value in (raw_payload or {}).items():
        key = _normalize_shortcut_key(raw_key)
        if not key:
            continue
        if key != "token" and key not in received_keys and len(received_keys) < 10:
            received_keys.append(key[:40])
        if raw_value is None:
            continue
        if key == "type":
            normalized[key] = _normalize_shortcut_type(raw_value)
        elif key == "source":
            normalized[key] = _normalize_shortcut_source(raw_value)
        elif key in _SHORTCUT_APP_KEYS:
            detected_source = _normalize_shortcut_source(raw_value)
            if detected_source != "auto" and normalized.get("source", "auto") == "auto":
                normalized["source"] = detected_source
        elif key in _SHORTCUT_ENUM_FIELDS:
            normalized[key] = _clean_shortcut_enum(raw_value)
        elif isinstance(raw_value, str) and key in (
            "device_name",
            "device_uid",
            "app_version",
            "client_event_id",
        ):
            normalized[key] = raw_value.strip()
        else:
            normalized[key] = raw_value

    # Fallback para metadatos de conexión/fuente enviados por query string en lugar del cuerpo JSON.
    # No se lee texto de pagos ni montos desde la URL para evitar exponer datos sensibles en logs.
    if request.query_params:
        query_normalized = {
            _normalize_shortcut_key(key): value
            for key, value in request.query_params.items()
        }
        for field in _SHORTCUT_QUERY_META_FIELDS:
            if not str(normalized.get(field) or "").strip() and field in query_normalized:
                value = query_normalized[field]
                if value is not None:
                    if field == "type":
                        normalized[field] = _normalize_shortcut_type(value)
                    elif field == "source":
                        normalized[field] = _normalize_shortcut_source(value)
                    elif field in _SHORTCUT_ENUM_FIELDS:
                        normalized[field] = _clean_shortcut_enum(value)
                    else:
                        normalized[field] = str(value).strip()

    if normalized.get("type") == "connection":
        if not str(normalized.get("device_name") or "").strip() and not str(
            normalized.get("device_uid") or ""
        ).strip():
            normalized["device_name"] = "iPhone · Atajos"
    return normalized, received_keys


class NuvviPayShortcutIngestView(APIView):
    """Webhook de ingesta para Atajos iOS y automatizaciones del teléfono."""

    permission_classes = [AllowAny]
    authentication_classes = []

    def _extract_token(self, request, payload: dict | None = None) -> str:
        raw = (request.META.get("HTTP_X_NUVVIPAY_KEY") or "").strip()
        if raw:
            return raw
        header = (request.META.get("HTTP_AUTHORIZATION") or "").strip()
        if header.lower().startswith("bearer "):
            header_token = header[7:].strip()
            if header_token:
                return header_token
        query_token = (request.query_params.get("token") or "").strip()
        if query_token:
            return query_token
        if isinstance(payload, dict):
            return str(payload.get("token") or "").strip()
        return ""

    def post(self, request):
        raw_token = self._extract_token(request)
        raw_payload: dict | None = None
        if not raw_token:
            try:
                raw_payload = _read_shortcut_raw_payload(request)
            except (UnsupportedMediaType, ParseError):
                raw_payload = {}
            normalized_for_token, _ = _normalize_shortcut_payload(request, raw_payload)
            raw_token = self._extract_token(request, normalized_for_token)

        config, company = resolve_shortcut_token(raw_token)
        if not config or not company:
            return Response(
                {"code": "invalid_token", "detail": "Token de conexión iPhone inválido o revocado."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        if raw_payload is None:
            raw_payload = _read_shortcut_raw_payload(request)
        payload, received_keys = _normalize_shortcut_payload(request, raw_payload)
        payload.pop("token", None)

        try:
            require_nuvvipay_feature(company, "ios_shortcuts")
            serializer = NuvviPayIngestSerializer(data=payload)
            if not serializer.is_valid():
                if "non_field_errors" in serializer.errors:
                    errors = [str(item) for item in serializer.errors["non_field_errors"]]
                    return Response(
                        {
                            "code": "validation_error",
                            "non_field_errors": errors,
                            "detail": errors[0],
                            "received_keys": received_keys,
                            "expected_connection": {
                                "type": "connection",
                                "device_name": "iPhone Caja",
                            },
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
            result = ingest_nuvvipay_event(
                company,
                company.tenant,
                serializer.validated_data,
                channel="ios_shortcut",
                identity=config.shortcut_token_prefix,
            )
        except NuvviPayError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        config.shortcut_token_last_used_at = timezone.now()
        config.save(update_fields=["shortcut_token_last_used_at", "updated_at"])
        result["channel"] = "ios_shortcut"
        response_status = status.HTTP_201_CREATED if result.get("created") else status.HTTP_200_OK
        return Response(result, status=response_status)


class NuvviPayAppDeviceRegisterView(NuvviPayBaseView):
    """Registra o re-vincula automáticamente el dispositivo autenticado (sin código)."""

    @extend_schema(request=NuvviPayDeviceRegisterSerializer, responses={200: dict})
    def post(self, request):
        company, tenant, _role, _role_label, summary = self.resolve_company(request, require_active=True)
        serializer = NuvviPayDeviceRegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        device = auto_link_device(
            request.user,
            company,
            tenant,
            device_uid=serializer.validated_data["device_uid"],
            name=serializer.validated_data.get("name", ""),
            platform=serializer.validated_data.get("platform", "android"),
            app_version=serializer.validated_data.get("app_version", ""),
        )
        config = get_or_create_config(company)
        write_audit_log(
            request=request,
            actor=request.user,
            tenant=tenant,
            action="nuvvipay_dispositivo_vinculado_automatico",
            entity="nuvvipay.device",
            entity_id=device.id,
            message="Dispositivo vinculado automáticamente a NuvviPay.",
            metadata={
                "company_id": str(company.id),
                "device_id": str(device.id),
                "platform": device.platform,
                "device_name": device.name,
            },
        )
        return Response(
            {
                "device": serialize_device(device),
                "company": {
                    "id": str(company.id),
                    "tenant_id": company.tenant_id,
                    "legal_name": company.legal_name,
                    "trade_name": company.trade_name,
                    "nit": company.nit,
                },
                "subscription": summary,
                "config": serialize_config(config),
                "websocket_path": "/ws/nuvvipay/",
            },
        )


class NuvviPayAppPairingClaimView(NuvviPayBaseView):
    @extend_schema(request=NuvviPayPairingClaimSerializer, responses={200: dict})
    def post(self, request):
        serializer = NuvviPayPairingClaimSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        device, company, tenant, pairing = claim_pairing_code(
            request.user,
            code=data["code"],
            device_uid=data["device_uid"],
            name=data.get("name", ""),
            platform=data.get("platform", "android"),
            app_version=data.get("app_version", ""),
        )
        config = get_or_create_config(company)
        summary = get_subscription_summary(company)
        write_audit_log(
            request=request,
            actor=request.user,
            tenant=tenant,
            action="nuvvipay_dispositivo_vinculado",
            entity="nuvvipay.device",
            entity_id=device.id,
            message="Dispositivo vinculado a NuvviPay.",
            metadata={
                "company_id": str(company.id),
                "device_id": str(device.id),
                "platform": device.platform,
                "pairing_id": str(pairing.id),
            },
        )
        return Response(
            {
                "device": serialize_device(device),
                "company": {
                    "id": str(company.id),
                    "tenant_id": company.tenant_id,
                    "legal_name": company.legal_name,
                    "trade_name": company.trade_name,
                    "nit": company.nit,
                },
                "subscription": summary,
                "config": serialize_config(config),
                "websocket_path": "/ws/nuvvipay/",
            },
        )


def _voice_audio_response(mp3_bytes: bytes, *, text: str, voice: str, filename: str) -> HttpResponse:
    response = HttpResponse(mp3_bytes, content_type="audio/mpeg")
    response["Cache-Control"] = f"private, max-age={VOICE_CACHE_TTL_SECONDS}"
    response["Content-Disposition"] = f'inline; filename="{filename}"'
    response["X-NuvviPay-Voice"] = voice
    response["X-NuvviPay-TTL-Seconds"] = str(VOICE_CACHE_TTL_SECONDS)
    response["X-NuvviPay-Announcement"] = quote(text, safe=" ")
    return response


class NuvviPayMovementVoiceView(NuvviPayBaseView):
    """Genera audio MP3 neuronal para anunciar un movimiento real de la empresa."""

    def get(self, request, movement_id):
        company, _tenant, _role, _label, _summary = self.resolve_company(request, require_active=True)
        require_nuvvipay_feature(company, "voice_alerts")
        movement = (
            NuvviPayMovement.objects.select_related("device")
            .filter(pk=movement_id, company=company)
            .first()
        )
        if not movement:
            raise NuvviPayError("movement_not_found", "El movimiento no existe en esta empresa.", 404)
        config = get_or_create_config(company)
        voice = resolve_voice(request.query_params.get("voice") or config.voice_id or DEFAULT_VOICE)
        text = build_payment_announcement_text(
            amount_cop=movement.amount_cop,
            device_name=movement.device.name if movement.device_id and movement.device else "",
            source=movement.source,
        )
        try:
            mp3_bytes = synthesize_speech_mp3(text, voice=voice)
        except VoiceSynthesisError as exc:
            return Response(
                {"code": "voice_unavailable", "detail": str(exc), "announcement": text},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return _voice_audio_response(
            mp3_bytes,
            text=text,
            voice=voice,
            filename=f"nuvvipay-{str(movement.id)[:8]}.mp3",
        )


class NuvviPayVoicePreviewView(NuvviPayBaseView):
    """Genera audio MP3 de vista previa para probar voces y montos (ej: 80, 10000, 45000)."""

    def get(self, request):
        company, _tenant, _role, _label, _summary = self.resolve_company(request, require_active=True)
        require_nuvvipay_feature(company, "voice_alerts")
        config = get_or_create_config(company)
        voice = resolve_voice(request.query_params.get("voice") or config.voice_id or DEFAULT_VOICE)
        raw_amount = request.query_params.get("amount_cop") or "10000"
        try:
            amount_cop = int(str(raw_amount).replace(".", "").replace(",", "").strip())
        except (TypeError, ValueError):
            amount_cop = 10000
        amount_cop = max(1, min(amount_cop, 999_999_999_999))
        source = normalize_source_hint(request.query_params.get("source") or "nequi")
        if source == "auto":
            source = "nequi"
        device_name = str(request.query_params.get("device_name") or "iPhone Caja").strip()
        text = build_payment_announcement_text(
            amount_cop=amount_cop,
            device_name=device_name,
            source=source,
        )
        try:
            mp3_bytes = synthesize_speech_mp3(text, voice=voice)
        except VoiceSynthesisError as exc:
            return Response(
                {"code": "voice_unavailable", "detail": str(exc), "announcement": text},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return _voice_audio_response(
            mp3_bytes,
            text=text,
            voice=voice,
            filename="nuvvipay-preview.mp3",
        )


class NuvviPayVoiceOptionsView(NuvviPayBaseView):
    """Lista las voces neuronales disponibles para anuncios NuvviPay."""

    def get(self, request):
        company, _tenant, _role, _label, _summary = self.resolve_company(request, require_active=True)
        config = get_or_create_config(company)
        return Response(
            {
                "default_voice": DEFAULT_VOICE,
                "selected_voice": resolve_voice(config.voice_id),
                "ttl_seconds": VOICE_CACHE_TTL_SECONDS,
                "voices": VOICE_CATALOG,
            }
        )
