from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from django.utils import timezone

from .models import WebhookDelivery, WebhookEndpoint

WEBHOOK_EVENT_CATALOG: list[dict[str, str]] = [
    {"code": "*", "label": "Todos los eventos (*)", "category": "Global"},
    {"code": "invoice.validated", "label": "Factura electrónica validada", "category": "Facturación"},
    {"code": "invoice.rejected", "label": "Factura electrónica rechazada", "category": "Facturación"},
    {"code": "note.validated", "label": "Nota crédito / débito validada", "category": "Notas"},
    {"code": "note.rejected", "label": "Nota crédito / débito rechazada", "category": "Notas"},
    {"code": "pos.sale.validated", "label": "Venta POS electrónica validada", "category": "POS"},
    {"code": "pos.return.validated", "label": "Devolución POS validada", "category": "POS"},
    {"code": "support_document.validated", "label": "Documento Soporte validado", "category": "Documento Soporte"},
    {"code": "radian.event.accepted", "label": "Evento RADIAN aceptado", "category": "RADIAN"},
    {"code": "quota.exhausted", "label": "Cupo de documentos agotado", "category": "Cupos"},
    {"code": "quota.low", "label": "Cupo de documentos bajo", "category": "Cupos"},
    {"code": "nuvvipay.movement.created", "label": "Pago recibido en NuvviPay", "category": "NuvviPay"},
    {"code": "nuvvipay.device.connected", "label": "Dispositivo NuvviPay conectado", "category": "NuvviPay"},
    {"code": "nuvvipay.device.updated", "label": "Dispositivo NuvviPay actualizado", "category": "NuvviPay"},
    {"code": "nuvvipay.config.updated", "label": "Configuración NuvviPay actualizada", "category": "NuvviPay"},
]

ALLOWED_EVENT_CODES = {item["code"] for item in WEBHOOK_EVENT_CATALOG}


def validate_webhook_url(url: str) -> str:
    cleaned = (url or "").strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc:
        raise ValueError("Ingresa una URL válida que inicie con https://.")
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and host not in {"localhost", "127.0.0.1"}:
        raise ValueError("Por seguridad, las URLs externas deben usar HTTPS.")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local or ip.is_multicast or (ip.is_private and host != "127.0.0.1"):
            raise ValueError("La URL destino no puede apuntar a direcciones privadas o de metadatos.")
    except ValueError as exc:
        if "direcciones privadas" in str(exc):
            raise
    return cleaned


def sign_webhook_payload(secret: str, raw_body: bytes, timestamp: str) -> str:
    signed_content = f"{timestamp}.".encode("utf-8") + raw_body
    digest = hmac.new(secret.encode("utf-8"), signed_content, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def deliver_to_endpoint(
    endpoint: WebhookEndpoint,
    *,
    event_type: str,
    data: dict[str, Any],
    event_id: str | None = None,
    timeout: int = 5,
) -> WebhookDelivery:
    evt_id = event_id or str(uuid.uuid4())
    now = timezone.now()
    timestamp = str(int(now.timestamp()))
    envelope = {
        "id": evt_id,
        "event": event_type,
        "created_at": now.isoformat(),
        "company_id": str(endpoint.company_id or ""),
        "data": data,
    }
    raw_body = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    secret = endpoint.get_signing_secret()
    signature = sign_webhook_payload(secret, raw_body, timestamp) if secret else ""

    req = urllib.request.Request(
        endpoint.url,
        data=raw_body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Nuvvi-Webhooks/1.0",
            "X-Nuvvi-Event": event_type,
            "X-Nuvvi-Delivery": evt_id,
            "X-Nuvvi-Timestamp": timestamp,
            "X-Nuvvi-Signature": signature,
        },
    )

    started = time.monotonic()
    http_status: int | None = None
    excerpt = ""
    delivery_status = WebhookDelivery.DeliveryStatus.FAILED

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            http_status = int(resp.getcode() or 200)
            excerpt = resp.read(500).decode("utf-8", errors="replace")
            if 200 <= http_status < 300:
                delivery_status = WebhookDelivery.DeliveryStatus.DELIVERED
    except urllib.error.HTTPError as exc:
        http_status = int(exc.code or 500)
        try:
            excerpt = exc.read(500).decode("utf-8", errors="replace")
        except Exception:
            excerpt = str(exc)
    except Exception as exc:
        excerpt = str(exc)[:500]

    latency_ms = max(1, int((time.monotonic() - started) * 1000))
    endpoint.last_delivered_at = timezone.now()
    endpoint.last_status_code = http_status
    endpoint.save(update_fields=["last_delivered_at", "last_status_code", "updated_at"])

    return WebhookDelivery.objects.create(
        endpoint=endpoint,
        event_id=evt_id,
        event_type=event_type,
        payload=envelope,
        status=delivery_status,
        http_status=http_status,
        latency_ms=latency_ms,
        response_excerpt=excerpt[:500],
    )


def dispatch_webhook_event(company, event_type: str, data: dict[str, Any], *, event_id: str | None = None) -> list[WebhookDelivery]:
    if not company:
        return []
    endpoints = WebhookEndpoint.objects.filter(
        tenant_id=company.tenant_id,
        company=company,
        is_active=True,
        status=WebhookEndpoint.Status.ACTIVE,
    )
    deliveries: list[WebhookDelivery] = []
    for endpoint in endpoints:
        if endpoint.matches_event(event_type):
            deliveries.append(deliver_to_endpoint(endpoint, event_type=event_type, data=data, event_id=event_id))
    return deliveries
