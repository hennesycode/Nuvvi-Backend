from __future__ import annotations

from dataclasses import dataclass
from typing import Any


MATIAS_CONTINGENCY_CAPABILITIES: dict[str, bool] = {
    # Fail-closed: MATIAS API type_document_id=10 (contingencia tipo 04) is not enabled for
    # autonomous offline signing until verified that MATIAS preserves CUFE/timestamp without resend().
    "type_04_auto_emission": False,
    "type_03_paper_transcription": True,
    "queue_and_reconcile": True,
    "webhooks": True,
}


@dataclass(frozen=True)
class FiscalErrorClassification:
    category: str
    retryable: bool
    reconcile_first: bool
    affects_dian_health: bool
    affects_matias_health: bool
    user_action_required: bool
    dian_protocol: str  # "5s_3x" | "2m_3x" | "none"
    error_code: str
    summary: str


class FiscalErrorClassifier:
    """Deterministic classifier for MATIAS/DIAN transmission errors (DIAN Anexo Técnico 1.9 Cap. 12)."""

    _CONFLICT_RECONCILE_CODES = {
        "DOCUMENT_IN_TRANSMISSION",
        "DOCUMENT_IN_VALIDATION",
        "DOCUMENT_ALREADY_EXISTS",
        "ALREADY_EXISTS",
    }

    _CONFIG_KEYWORDS = (
        "TOKEN",
        "UNAUTHORIZED",
        "FORBIDDEN",
        "CERTIFICATE",
        "CERTIFICADO",
        "RESOLUTION",
        "RESOLUCION",
        "EXPIRED",
        "VENCIDO",
        "CUPO",
        "QUOTA",
    )

    _DIAN_OUTAGE_CODES = (
        "DIAN_UNAVAILABLE",
        "DIAN_DOWN",
        "DIAN_SERVICE_UNAVAILABLE",
        "SERVICIO DIAN NO DISPONIBLE",
        "INDISPONIBILIDAD DIAN",
    )

    _DIAN_TIMEOUT_KEYWORDS = (
        "TIMEOUT",
        "TIMED OUT",
        "READ TIMED OUT",
        "GATEWAY TIME-OUT",
        "GATEWAY TIMEOUT",
        "DIAN_TIMEOUT",
    )

    @classmethod
    def classify(
        cls,
        *,
        http_status: int | None = None,
        provider_code: str = "",
        message: str = "",
        is_timeout: bool = False,
        is_network_error: bool = False,
        payload: dict[str, Any] | None = None,
    ) -> FiscalErrorClassification:
        code_upper = (provider_code or "").strip().upper()
        msg_upper = (message or "").strip().upper()
        payload_dict = payload if isinstance(payload, dict) else {}
        payload_code = str(payload_dict.get("code") or payload_dict.get("error_code") or "").strip().upper()
        effective_code = code_upper or payload_code

        # 1. Explicit MATIAS ambiguous / in-flight states -> MUST reconcile first, NOT a global outage
        if effective_code == "DIAN_STATUS_UNAVAILABLE" or "DIAN_STATUS_UNAVAILABLE" in msg_upper:
            return FiscalErrorClassification(
                category="uncertain_transmission",
                retryable=True,
                reconcile_first=True,
                affects_dian_health=False,
                affects_matias_health=False,
                user_action_required=False,
                dian_protocol="2m_3x",
                error_code="DIAN_STATUS_UNAVAILABLE",
                summary="Estado DIAN aún sin confirmar por el proveedor. Se conciliará automáticamente antes de reintentar.",
            )

        if effective_code == "DOCUMENT_POSSIBLY_SENT" or "DOCUMENT_POSSIBLY_SENT" in msg_upper:
            return FiscalErrorClassification(
                category="uncertain_transmission",
                retryable=True,
                reconcile_first=True,
                affects_dian_health=False,
                affects_matias_health=False,
                user_action_required=False,
                dian_protocol="2m_3x",
                error_code="DOCUMENT_POSSIBLY_SENT",
                summary="El documento pudo haberse transmitido. Se consultará su estado fiscal antes de cualquier reenvío.",
            )

        if http_status == 409 or effective_code in cls._CONFLICT_RECONCILE_CODES:
            return FiscalErrorClassification(
                category="uncertain_transmission",
                retryable=True,
                reconcile_first=True,
                affects_dian_health=False,
                affects_matias_health=False,
                user_action_required=False,
                dian_protocol="5s_3x",
                error_code=effective_code or "HTTP_409",
                summary="El documento se encuentra en validación o ya fue recibido. Se conciliará su estado oficial.",
            )

        # 2. Timeouts / HTTP 504 -> DIAN 2-minute delay protocol (numeral 12.4)
        if is_timeout or http_status == 504 or any(kw in msg_upper for kw in cls._DIAN_TIMEOUT_KEYWORDS):
            return FiscalErrorClassification(
                category="dian_timeout",
                retryable=True,
                reconcile_first=True,
                affects_dian_health=True,
                affects_matias_health=False,
                user_action_required=False,
                dian_protocol="2m_3x",
                error_code=effective_code or ("HTTP_504" if http_status == 504 else "TIMEOUT"),
                summary="Demora o timeout en la respuesta fiscal. Se aplicará conciliación y protocolo de espera DIAN.",
            )

        # 3. Network / connection errors -> reconcile first (packet may have reached MATIAS)
        if is_network_error:
            return FiscalErrorClassification(
                category="network_error",
                retryable=True,
                reconcile_first=True,
                affects_dian_health=False,
                affects_matias_health=True,
                user_action_required=False,
                dian_protocol="5s_3x",
                error_code=effective_code or "NETWORK_ERROR",
                summary="Error de conectividad temporal al transmitir. El documento quedó en cola de recuperación automática.",
            )

        # 4. Authentication / commercial / config errors -> never retry automatically, never declare outage
        if http_status in (401, 403) or any(kw in code_upper for kw in cls._CONFIG_KEYWORDS):
            return FiscalErrorClassification(
                category="config_error",
                retryable=False,
                reconcile_first=False,
                affects_dian_health=False,
                affects_matias_health=False,
                user_action_required=True,
                dian_protocol="none",
                error_code=effective_code or f"HTTP_{http_status or 401}",
                summary="Error de credenciales, certificado, resolución o cupo. Requiere revisión de configuración.",
            )

        # 5. Validation / fiscal rejection (422 / 400) -> user must correct data, not a contingency outage
        if http_status in (400, 422):
            return FiscalErrorClassification(
                category="fiscal_rejected",
                retryable=False,
                reconcile_first=False,
                affects_dian_health=False,
                affects_matias_health=False,
                user_action_required=True,
                dian_protocol="none",
                error_code=effective_code or f"HTTP_{http_status}",
                summary="Documento rechazado por validación fiscal o de datos. Revisa el detalle para corregirlo.",
            )

        # 6. Rate limiting (429) -> retryable with backoff, no outage declaration
        if http_status == 429:
            return FiscalErrorClassification(
                category="transient_retryable",
                retryable=True,
                reconcile_first=False,
                affects_dian_health=False,
                affects_matias_health=False,
                user_action_required=False,
                dian_protocol="5s_3x",
                error_code=effective_code or "HTTP_429",
                summary="Límite temporal de peticiones del proveedor. Se reintentará automáticamente con espera progresiva.",
            )

        # 7. Explicit DIAN outage
        if any(code in effective_code or code in msg_upper for code in cls._DIAN_OUTAGE_CODES):
            return FiscalErrorClassification(
                category="dian_unavailable",
                retryable=True,
                reconcile_first=True,
                affects_dian_health=True,
                affects_matias_health=False,
                user_action_required=False,
                dian_protocol="5s_3x",
                error_code=effective_code or "DIAN_UNAVAILABLE",
                summary="Indisponibilidad reportada en los servicios de la DIAN. Se activará seguimiento y cola automática.",
            )

        # 8. Provider 5xx (500, 502, 503) -> MATIAS unavailable / uncertain transmission
        if http_status is not None and http_status >= 500:
            return FiscalErrorClassification(
                category="matias_unavailable",
                retryable=True,
                reconcile_first=True,
                affects_dian_health=False,
                affects_matias_health=True,
                user_action_required=False,
                dian_protocol="5s_3x",
                error_code=effective_code or f"HTTP_{http_status}",
                summary="El proveedor fiscal respondió con error temporal. Se conciliará y reintentará automáticamente.",
            )

        # 9. Fallback
        return FiscalErrorClassification(
            category="other",
            retryable=True,
            reconcile_first=True,
            affects_dian_health=False,
            affects_matias_health=False,
            user_action_required=False,
            dian_protocol="5s_3x",
            error_code=effective_code or "UNKNOWN_ERROR",
            summary="Incidencia no clasificada durante la transmisión. Se conciliará el estado del documento.",
        )
