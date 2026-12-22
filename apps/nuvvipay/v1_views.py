"""API pública NuvviPay v1 para plataformas externas autenticadas por API Key."""
from __future__ import annotations

from urllib.parse import quote

from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.db.models import Q
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.api_keys.authentication import ApiKeyAuthentication, HasValidApiKey

from .models import NuvviPayDevice, NuvviPayMovement
from .parsing import normalize_source_hint
from .serializers import NuvviPayIngestSerializer
from .services import (
    NuvviPayError,
    get_or_create_config,
    get_subscription_summary,
    ingest_nuvvipay_event,
    movement_stats,
    require_active_subscription,
    require_nuvvipay_feature,
    serialize_config,
    serialize_device,
    serialize_movement,
)
from .voice import (
    DEFAULT_VOICE,
    VOICE_CACHE_TTL_SECONDS,
    VOICE_CATALOG,
    VoiceSynthesisError,
    build_payment_announcement_text,
    resolve_voice,
    synthesize_speech_mp3,
)


class NuvviPayV1BaseView(APIView):
    authentication_classes = [ApiKeyAuthentication]
    permission_classes = [HasValidApiKey]

    def company_context(self):
        company = self.request.api_company
        return company, company.tenant


class NuvviPayV1EventsView(NuvviPayV1BaseView):
    """Recibe una señal de conexión o un pago desde una plataforma externa."""

    def post(self, request):
        company, tenant = self.company_context()
        try:
            require_nuvvipay_feature(company, "api_access")
            serializer = NuvviPayIngestSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            result = ingest_nuvvipay_event(
                company,
                tenant,
                serializer.validated_data,
                channel="api",
                identity=f"api-key-{request.api_key.pk}",
            )
        except NuvviPayError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        result["channel"] = "api"
        response_status = status.HTTP_201_CREATED if result.get("created") else status.HTTP_200_OK
        return Response(result, status=response_status)


class NuvviPayV1MovementsView(NuvviPayV1BaseView):
    """Lista los movimientos NuvviPay de la empresa con filtros y paginación."""

    def get(self, request):
        company, _tenant = self.company_context()
        try:
            require_active_subscription(company)
        except NuvviPayError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        queryset = (
            NuvviPayMovement.objects.select_related("device", "company__nuvvipay_config")
            .filter(company=company)
        )
        source = (request.query_params.get("source") or "").strip().lower()
        kind = (request.query_params.get("kind") or "").strip().lower()
        search = (request.query_params.get("search") or "").strip()
        if source in NuvviPayMovement.Source.values:
            queryset = queryset.filter(source=source)
        if kind in NuvviPayMovement.Kind.values:
            queryset = queryset.filter(kind=kind)
        if search:
            query = (
                Q(sender_name__icontains=search)
                | Q(title__icontains=search)
                | Q(body__icontains=search)
                | Q(raw_text__icontains=search)
                | Q(device__name__icontains=search)
            )
            if search.isdigit():
                query |= Q(amount_cop=int(search))
            queryset = queryset.filter(query)
        queryset = queryset.order_by("-received_at", "-created_at")
        try:
            page_size = int(request.query_params.get("page_size") or 50)
        except (TypeError, ValueError):
            page_size = 50
        page_size = max(1, min(page_size, 200))
        paginator = Paginator(queryset, page_size)
        try:
            page = paginator.page(request.query_params.get("page") or 1)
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
            }
        )


class NuvviPayV1DevicesView(NuvviPayV1BaseView):
    """Lista los dispositivos vinculados de la empresa."""

    def get(self, request):
        company, _tenant = self.company_context()
        try:
            require_active_subscription(company)
        except NuvviPayError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        devices = (
            NuvviPayDevice.objects.select_related("paired_by")
            .filter(company=company, is_active=True)
            .order_by("-created_at")
        )
        return Response({"results": [serialize_device(device) for device in devices]})


class NuvviPayV1StatusView(NuvviPayV1BaseView):
    """Estado de la integración NuvviPay y catálogo de endpoints disponibles."""

    def get(self, request):
        company, _tenant = self.company_context()
        config = get_or_create_config(company)
        summary = get_subscription_summary(company)
        return Response(
            {
                "api_version": "v1",
                "company": {
                    "id": str(company.id),
                    "tenant_id": company.tenant_id,
                    "legal_name": company.legal_name,
                    "trade_name": company.trade_name,
                    "nit": company.nit,
                },
                "subscription": summary,
                "subscription_active": summary["is_active"],
                "config": serialize_config(config),
                "stats": movement_stats(company) if summary["is_active"] else {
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
                    "active_devices": NuvviPayDevice.objects.filter(company=company, is_active=True).count(),
                    "online_devices": 0,
                },
                "server_time": timezone.now().isoformat(),
                "endpoints": {
                    "events": request.build_absolute_uri("/api/v1/nuvvipay/events/"),
                    "movements": request.build_absolute_uri("/api/v1/nuvvipay/movements/"),
                    "movement_voice": request.build_absolute_uri("/api/v1/nuvvipay/movements/{id}/voice/"),
                    "voice_options": request.build_absolute_uri("/api/v1/nuvvipay/voice/options/"),
                    "voice_preview": request.build_absolute_uri("/api/v1/nuvvipay/voice/preview/"),
                    "devices": request.build_absolute_uri("/api/v1/nuvvipay/devices/"),
                    "websocket_path": "/ws/nuvvipay/",
                },
                "websocket_auth": {
                    "headers": ["X-API-Public-Key", "X-API-Secret-Key"],
                    "authorization": "ApiKey <public_key>:<secret_key>",
                    "query_params": ["api_public_key", "api_secret_key"],
                },
                "voice": {
                    "selected_voice": resolve_voice(config.voice_id),
                    "default_voice": DEFAULT_VOICE,
                    "ttl_seconds": VOICE_CACHE_TTL_SECONDS,
                },
                "supported_sources": [
                    {"code": "nequi", "label": "Nequi"},
                    {"code": "daviplata", "label": "Daviplata"},
                    {"code": "bancolombia", "label": "Bancolombia"},
                ],
                "events_out": [
                    "nuvvipay.movement.created",
                    "nuvvipay.device.connected",
                    "nuvvipay.device.updated",
                    "nuvvipay.config.updated",
                ],
            }
        )


def _v1_audio_response(mp3_bytes: bytes, *, text: str, voice: str, filename: str) -> HttpResponse:
    response = HttpResponse(mp3_bytes, content_type="audio/mpeg")
    response["Cache-Control"] = f"private, max-age={VOICE_CACHE_TTL_SECONDS}"
    response["Content-Disposition"] = f'inline; filename="{filename}"'
    response["X-NuvviPay-Voice"] = voice
    response["X-NuvviPay-TTL-Seconds"] = str(VOICE_CACHE_TTL_SECONDS)
    response["X-NuvviPay-Announcement"] = quote(text, safe=" ")
    return response


class NuvviPayV1MovementVoiceView(NuvviPayV1BaseView):
    """Devuelve audio MP3 neuronal en tiempo real (caché efímero 30 min) para un pago."""

    def get(self, request, movement_id):
        company, _tenant = self.company_context()
        try:
            require_nuvvipay_feature(company, "api_access")
            require_nuvvipay_feature(company, "voice_alerts")
        except NuvviPayError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        movement = (
            NuvviPayMovement.objects.select_related("device")
            .filter(pk=movement_id, company=company)
            .first()
        )
        if not movement:
            return Response(
                {"code": "movement_not_found", "detail": "El movimiento no existe en esta empresa."},
                status=status.HTTP_404_NOT_FOUND,
            )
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
        return _v1_audio_response(
            mp3_bytes,
            text=text,
            voice=voice,
            filename=f"nuvvipay-{str(movement.id)[:8]}.mp3",
        )


class NuvviPayV1VoicePreviewView(NuvviPayV1BaseView):
    """Genera audio MP3 efímero de vista previa para apps externas conectadas por API Key."""

    def get(self, request):
        company, _tenant = self.company_context()
        try:
            require_active_subscription(company)
        except NuvviPayError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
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
        return _v1_audio_response(
            mp3_bytes,
            text=text,
            voice=voice,
            filename="nuvvipay-preview.mp3",
        )


class NuvviPayV1VoiceOptionsView(NuvviPayV1BaseView):
    """Lista las voces neuronales disponibles y la voz configurada de la empresa."""

    def get(self, request):
        company, _tenant = self.company_context()
        try:
            require_active_subscription(company)
        except NuvviPayError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        config = get_or_create_config(company)
        return Response(
            {
                "default_voice": DEFAULT_VOICE,
                "selected_voice": resolve_voice(config.voice_id),
                "ttl_seconds": VOICE_CACHE_TTL_SECONDS,
                "voices": VOICE_CATALOG,
            }
        )
