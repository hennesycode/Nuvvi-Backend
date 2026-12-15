"""Proveedores extensibles para envío de correos electrónicos de facturación."""
from __future__ import annotations

import base64
import json
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass

from django.conf import settings
from django.core.mail import EmailMultiAlternatives


class EmailProviderError(Exception):
    def __init__(self, message: str, *, code: str = "email_provider_error", transient: bool = False):
        super().__init__(message)
        self.code = code
        self.transient = transient


@dataclass(frozen=True)
class EmailAttachment:
    filename: str
    content: bytes
    mime_type: str = "application/octet-stream"


@dataclass(frozen=True)
class EmailMessagePayload:
    to: list[str]
    subject: str
    html_body: str
    text_body: str
    from_email: str
    from_name: str
    reply_to: str = ""
    attachments: tuple[EmailAttachment, ...] = ()


class BaseEmailProvider:
    name = "base"

    def send(self, message: EmailMessagePayload) -> str:
        raise NotImplementedError


class BrevoEmailProvider(BaseEmailProvider):
    """Envío transaccional seguro vía API HTTPS v3 de Brevo."""

    name = "brevo"
    endpoint = "https://api.brevo.com/v3/smtp/email"

    def __init__(self, *, api_key: str, timeout: int = 20):
        self.api_key = (api_key or "").strip()
        self.timeout = timeout

    def send(self, message: EmailMessagePayload) -> str:
        if not self.api_key:
            raise EmailProviderError(
                "BREVO_API_KEY no está configurada en el servidor.",
                code="brevo_not_configured",
                transient=False,
            )
        if not message.from_email:
            raise EmailProviderError(
                "EMAIL_FROM_ADDRESS no está configurada en el servidor.",
                code="sender_not_configured",
                transient=False,
            )
        body: dict = {
            "sender": {
                "email": message.from_email,
                **({"name": message.from_name} if message.from_name else {}),
            },
            "to": [{"email": addr} for addr in message.to],
            "subject": message.subject,
            "htmlContent": message.html_body,
            "textContent": message.text_body,
        }
        if message.reply_to:
            body["replyTo"] = {"email": message.reply_to}
        if message.attachments:
            body["attachment"] = [
                {
                    "name": item.filename,
                    "content": base64.b64encode(item.content).decode("ascii"),
                }
                for item in message.attachments
            ]
        raw = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.endpoint,
            data=raw,
            method="POST",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "api-key": self.api_key,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw_resp = resp.read(65536).decode("utf-8", "ignore")
                data = json.loads(raw_resp) if raw_resp else {}
                return str(data.get("messageId") or "")[:160]
        except urllib.error.HTTPError as exc:
            err_body = exc.read(2048).decode("utf-8", "ignore")
            detail = err_body
            try:
                parsed = json.loads(err_body)
                detail = str(parsed.get("message") or parsed.get("code") or err_body)
            except Exception:
                pass
            if exc.code in (401, 403):
                raise EmailProviderError(
                    "Brevo rechazó la API key configurada.",
                    code="brevo_auth_error",
                    transient=False,
                ) from exc
            transient = exc.code in (408, 429, 500, 502, 503, 504)
            raise EmailProviderError(
                f"Brevo respondió HTTP {exc.code}: {detail[:300]}",
                code=f"brevo_http_{exc.code}",
                transient=transient,
            ) from exc
        except (urllib.error.URLError, ssl.SSLError, OSError, TimeoutError) as exc:
            raise EmailProviderError(
                f"Error de red al conectar con Brevo: {exc}",
                code="brevo_network_error",
                transient=True,
            ) from exc


class DjangoSmtpEmailProvider(BaseEmailProvider):
    """Proveedor genérico SMTP usando la configuración estándar de Django."""

    name = "smtp"

    def send(self, message: EmailMessagePayload) -> str:
        from_header = f"{message.from_name} <{message.from_email}>" if message.from_name else message.from_email
        reply_to = [message.reply_to] if message.reply_to else None
        email = EmailMultiAlternatives(
            subject=message.subject,
            body=message.text_body,
            from_email=from_header,
            to=message.to,
            reply_to=reply_to,
        )
        email.attach_alternative(message.html_body, "text/html")
        for item in message.attachments:
            email.attach(item.filename, item.content, item.mime_type)
        sent = email.send(fail_silently=False)
        if not sent:
            raise EmailProviderError("El servidor SMTP no confirmó el envío.", code="smtp_failed", transient=True)
        return "smtp-sent"


def get_email_provider_name() -> str:
    return str(getattr(settings, "EMAIL_DELIVERY_PROVIDER", "brevo") or "brevo").strip().lower()


def get_email_provider() -> BaseEmailProvider:
    provider = get_email_provider_name()
    if provider == "brevo":
        return BrevoEmailProvider(api_key=getattr(settings, "BREVO_API_KEY", ""))
    if provider == "smtp":
        return DjangoSmtpEmailProvider()
    raise EmailProviderError(
        f"Proveedor de correo no soportado: {provider}",
        code="unsupported_email_provider",
        transient=False,
    )
