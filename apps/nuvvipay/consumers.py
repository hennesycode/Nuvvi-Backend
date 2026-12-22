"""WebSocket de NuvviPay: autenticación JWT, suscripción activa y eventos por empresa."""
from __future__ import annotations

import json
from urllib.parse import parse_qs

from asgiref.sync import sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from .serializers import NuvviPayMovementInputSerializer
from .services import (
    NuvviPayError,
    authenticate_ws_api_key,
    authenticate_ws_token,
    company_group_name,
    create_movement,
    mark_device_offline,
    mark_device_online,
    mark_device_seen,
    resolve_ws_api_key_context,
    resolve_ws_context,
    serialize_config,
    serialize_device,
    serialize_movement,
)
from .voice import VOICE_CACHE_TTL_SECONDS, resolve_voice


class NuvviPayConsumer(AsyncJsonWebsocketConsumer):
    """Canal en tiempo real por empresa para web y app móvil.

    Eventos servidor -> cliente:
      connection.ready, pong, movement.created, movement.ack,
      config.updated, device.updated, error

    Acciones cliente -> servidor:
      ping, device.heartbeat, movement.create
    """

    async def connect(self):
        self.user = None
        self.api_key = None
        self.auth_type = "jwt"
        self.company = None
        self.tenant = None
        self.device = None
        self.group_name = None

        query = parse_qs((self.scope.get("query_string") or b"").decode("utf-8"))
        headers = {
            (k.decode("latin-1").lower() if isinstance(k, bytes) else str(k).lower()): (
                v.decode("latin-1") if isinstance(v, bytes) else str(v)
            )
            for k, v in (self.scope.get("headers") or [])
        }
        token = (query.get("token") or [""])[0]
        company_id = (query.get("company_id") or [""])[0] or None
        device_id = (query.get("device_id") or [""])[0] or None

        public_key = (
            headers.get("x-api-public-key")
            or (query.get("api_public_key") or [""])[0]
            or (query.get("public_key") or [""])[0]
        ).strip()
        secret_key = (
            headers.get("x-api-secret-key")
            or (query.get("api_secret_key") or [""])[0]
            or (query.get("secret_key") or [""])[0]
        ).strip()
        if not public_key and not secret_key:
            auth_header = (headers.get("authorization") or "").strip()
            if auth_header.startswith("ApiKey "):
                raw_pair = auth_header[7:].strip()
                if ":" in raw_pair:
                    public_key, secret_key = raw_pair.split(":", 1)
                    public_key = public_key.strip()
                    secret_key = secret_key.strip()
            elif auth_header.lower().startswith("bearer ") and not token:
                token = auth_header[7:].strip()

        user = None
        api_key_bundle = None
        if public_key or secret_key:
            api_key_bundle = await sync_to_async(authenticate_ws_api_key)(public_key, secret_key)
            if not api_key_bundle:
                await self.close(code=4401)
                return
            self.auth_type = "api_key"
        else:
            user = await sync_to_async(authenticate_ws_token)(token)
            if not user:
                await self.close(code=4401)
                return

        try:
            if api_key_bundle:
                api_key, company, tenant = api_key_bundle
                context = await sync_to_async(resolve_ws_api_key_context)(company, tenant, api_key)
                self.api_key = api_key
            else:
                context = await sync_to_async(resolve_ws_context)(user, company_id, device_id)
                self.user = user
        except NuvviPayError as exc:
            await self.accept()
            await self.send_json({"event": "error", **exc.as_dict()})
            await self.close(code=4403)
            return
        except PermissionDenied as exc:
            await self.accept()
            await self.send_json(
                {
                    "event": "error",
                    "code": "forbidden",
                    "detail": str(getattr(exc, "detail", exc)),
                },
            )
            await self.close(code=4403)
            return
        except Exception:
            await self.close(code=1011)
            return

        self.company = context["company"]
        self.tenant = context["tenant"]
        self.device = context["device"]
        self.group_name = company_group_name(self.company.id)

        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

        if self.device:
            await sync_to_async(mark_device_online)(self.device)
            await self._broadcast_device()

        await self.send_json(
            {
                "event": "connection.ready",
                "auth_type": self.auth_type,
                "company": {
                    "id": str(self.company.id),
                    "legal_name": self.company.legal_name,
                    "trade_name": self.company.trade_name,
                    "nit": self.company.nit,
                },
                "role": context["role"],
                "role_label": context["role_label"],
                "subscription": context["subscription"],
                "config": serialize_config(context["config"]),
                "voice_id": resolve_voice(context["config"].voice_id),
                "voice_ttl_seconds": VOICE_CACHE_TTL_SECONDS,
                "device": await self._serialize_device(self.device),
                "server_time": timezone.now().isoformat(),
                "websocket_path": "/ws/nuvvipay/",
            },
        )

    async def disconnect(self, close_code):
        if not self.group_name:
            return
        try:
            if self.device:
                device = await sync_to_async(mark_device_offline)(self.device)
                payload = await self._serialize_device(device)
                await self.channel_layer.group_send(
                    self.group_name,
                    {"type": "nuvvipay.device.updated", "device": payload},
                )
        except Exception:
            pass
        try:
            await self.channel_layer.group_discard(self.group_name, self.channel_name)
        except Exception:
            pass

    async def receive(self, text_data=None, bytes_data=None, **kwargs):
        if bytes_data is not None or (text_data and len(text_data) > 24000):
            await self.send_json(
                {
                    "event": "error",
                    "code": "invalid_payload",
                    "detail": "Mensaje no permitido o demasiado grande.",
                },
            )
            return
        await super().receive(text_data=text_data, bytes_data=bytes_data, **kwargs)

    async def receive_json(self, content, **kwargs):
        if not isinstance(content, dict):
            await self.send_json(
                {"event": "error", "code": "invalid_payload", "detail": "El mensaje debe ser un objeto JSON."},
            )
            return
        action = str(content.get("action") or "").strip()
        try:
            if action == "ping":
                if self.device:
                    await sync_to_async(mark_device_seen)(self.device)
                await self.send_json({"event": "pong", "server_time": timezone.now().isoformat()})
                return

            if action == "device.heartbeat":
                if not self.device:
                    await self.send_json(
                        {
                            "event": "error",
                            "code": "device_not_linked",
                            "detail": "Este dispositivo no está vinculado a NuvviPay.",
                        },
                    )
                    return
                await sync_to_async(mark_device_seen)(self.device)
                await self.send_json(
                    {
                        "event": "device.heartbeat.ack",
                        "device_id": str(self.device.id),
                        "server_time": timezone.now().isoformat(),
                    },
                )
                return

            if action == "movement.create":
                await self._handle_movement_create(content)
                return

            await self.send_json(
                {
                    "event": "error",
                    "code": "unsupported_action",
                    "detail": f"Acción no soportada: {action or 'vacía'}.",
                },
            )
        except Exception:
            await self.send_json(
                {
                    "event": "error",
                    "code": "internal_error",
                    "detail": "No se pudo procesar el mensaje.",
                },
            )

    async def _handle_movement_create(self, content: dict):
        client_request_id = content.get("client_request_id")
        payload = content.get("payload") if isinstance(content.get("payload"), dict) else content
        if not self.device:
            await self.send_json(
                {
                    "event": "error",
                    "code": "device_not_linked",
                    "client_request_id": client_request_id,
                    "detail": "Vincula este dispositivo para reportar movimientos.",
                },
            )
            return
        data = dict(payload)
        data["device_id"] = str(self.device.id)
        if not data.get("client_event_id"):
            data["client_event_id"] = client_request_id
        serializer = NuvviPayMovementInputSerializer(data=data)
        if not serializer.is_valid():
            await self.send_json(
                {
                    "event": "error",
                    "code": "validation_error",
                    "client_request_id": client_request_id,
                    "detail": "Datos de movimiento inválidos.",
                    "errors": serializer.errors,
                },
            )
            return
        try:
            movement, created = await sync_to_async(create_movement)(
                self.company,
                self.tenant,
                self.device,
                serializer.validated_data,
            )
        except NuvviPayError as exc:
            await self.send_json({"event": "error", "client_request_id": client_request_id, **exc.as_dict()})
            if exc.code in ("device_revoked", "device_not_linked"):
                await self.close(code=4403)
            return
        serialized = await sync_to_async(serialize_movement)(movement)
        if created:
            await self.channel_layer.group_send(
                self.group_name,
                {"type": "nuvvipay.movement.created", "movement": serialized},
            )
        await self.send_json(
            {
                "event": "movement.ack",
                "client_request_id": client_request_id,
                "created": created,
                "duplicated": not created,
                "movement": serialized,
            },
        )

    async def _serialize_device(self, device):
        if not device:
            return None
        return await sync_to_async(serialize_device)(device)

    async def _broadcast_device(self):
        if not self.device or not self.group_name:
            return
        payload = await self._serialize_device(self.device)
        await self.channel_layer.group_send(
            self.group_name,
            {"type": "nuvvipay.device.updated", "device": payload},
        )

    # Handlers de eventos enviados por group_send (los puntos se convierten en guiones bajos).
    async def nuvvipay_movement_created(self, event):
        await self.send_json({"event": "movement.created", "movement": event["movement"]})

    async def nuvvipay_config_updated(self, event):
        await self.send_json({"event": "config.updated", "config": event["config"]})

    async def nuvvipay_device_updated(self, event):
        await self.send_json({"event": "device.updated", "device": event["device"]})

    async def nuvvipay_device_revoked(self, event):
        device = event["device"]
        await self.send_json({"event": "device.updated", "device": device})
        if self.device and str(device["id"]) == str(self.device.id):
            await self.send_json(
                {
                    "event": "error",
                    "code": "device_revoked",
                    "detail": "Este dispositivo fue desvinculado de NuvviPay.",
                },
            )
            await self.close(code=4403)
