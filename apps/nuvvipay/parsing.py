"""Analizador de textos de notificaciones/SMS para NuvviPay.

Detecta ingresos recibidos por Nequi, Daviplata y Bancolombia a partir del
texto de una notificación o mensaje, y también acepta plataformas externas
que envíen la información ya estructurada.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

SOURCE_LABELS = {
    "nequi": "Nequi",
    "daviplata": "Daviplata",
    "bancolombia": "Bancolombia",
}

DIRECTION_INCOMING = "incoming"
DIRECTION_OUTGOING = "outgoing"
DIRECTION_UNKNOWN = "unknown"
DIRECTION_AMBIGUOUS = "ambiguous"

_INCOMING_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("recibiste", re.compile(r"\brecib(iste|io|imos|ieron)\b")),
    (
        "te_enviaron",
        re.compile(
            r"\bte\s+(envio|enviaron|transfirio|transfirieron|consigno|consignaron|deposito|depositaron|llego|acredito|ha\s+enviado|han\s+enviado)\b"
        ),
    ),
    ("has_recibido", re.compile(r"\bhas?\s+recibido\b")),
    (
        "pago_recibido",
        re.compile(
            r"\b(pago|transferencia|abono|ingreso|dinero|plata)\s+(recibid[oa]|acreditad[oa]|enviad[oa])\b"
        ),
    ),
    ("abono_ingreso", re.compile(r"\b(abono|ingreso|entrada\s+de\s+dinero)\b")),
    (
        "se_acredito",
        re.compile(r"\b(se\s+acredito|fue\s+acreditad[oa]|acreditamos|acreditado\s+a\s+tu)\b"),
    ),
    ("llego_plata", re.compile(r"\b(llego\s+tu\s+plata|te\s+llego|me\s+llego|llego\s+a\s+tu)\b")),
    ("saldo_aumento", re.compile(r"\b(saldo\s+aumento|aumento\s+tu\s+saldo|sumaste)\b")),
    ("transferencia_recibida", re.compile(r"\btransferencia\s+recibida\b")),
    (
        "cuenta_abonada",
        re.compile(r"\b(cuenta\s+(fue\s+)?abonada|abonad[oa]\s+a\s+tu\s+cuenta|transferencia\s+a\s+tu\s+cuenta)\b"),
    ),
]

_OUTGOING_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("enviaste", re.compile(r"\b(enviaste|has\s+enviado|transferencia\s+enviada|envio\s+exitoso)\b")),
    (
        "transferiste",
        re.compile(r"\b(transferiste|has\s+transferido|transferencia\s+(realizada|exitosa))\b"),
    ),
    (
        "pagaste",
        re.compile(r"\b(pagaste|has\s+pagado|pago\s+(exitoso|realizado|aprobado|completado))\b"),
    ),
    ("compraste", re.compile(r"\b(compra\s+(exitosa|realizada|aprobada)|compraste)\b")),
    ("retiraste", re.compile(r"\b(retiraste|retiro\s+(exitoso|realizado))\b")),
    ("recargaste", re.compile(r"\b(recargaste|recarga\s+(exitosa|realizada))\b")),
    ("debito", re.compile(r"\b(debito|debitad[oa]|descontad[oa]|saldo\s+disminuyo)\b")),
]

_NOISY_RULES: list[tuple[str, re.Pattern[str]]] = [
    (
        "codigo_otp",
        re.compile(r"\b(codigo\s+de\s+verificacion|otp|clave\s+dinamica|clave\s+de\s+seguridad|token\s+de\s+seguridad)\b"),
    ),
    (
        "promocion",
        re.compile(r"\b(sorteo|ganaste\s+un\s+premio|credito\s+preaprobado|prestamo\s+preaprobado)\b"),
    ),
]

_STRONG_INCOMING_NAMES = {
    "recibiste",
    "te_enviaron",
    "has_recibido",
    "pago_recibido",
    "llego_plata",
    "transferencia_recibida",
    "cuenta_abonada",
}

_SENDER_STOP_WORDS = {
    "nequi",
    "daviplata",
    "davivienda",
    "bancolombia",
    "tu",
    "su",
    "la",
    "el",
    "una",
    "un",
    "tu cuenta",
    "cuenta",
    "nequi negocios",
    "tu nequi",
    "tu daviplata",
    "la app",
    "la aplicacion",
    "parte",
    "tu banco",
}

_SENDER_REGEX = re.compile(
    r"\b(?:de|por\s+parte\s+de|enviado\s+por|hecho\s+por|remitente:?)\s+"
    r"([A-Za-zÁÉÍÓÚÜÑáéíóúüñ][A-Za-zÁÉÍÓÚÜÑáéíóúüñ\s.'-]{1,45}?)"
    r"(?=\s+(?:por|en|con|a\s+tu|a\s+la|el|hoy|gracias)\b|[.,;!?\n]|$)",
    re.IGNORECASE,
)
_FALLBACK_SENDER_REGEX = re.compile(
    r"\bde\s+([A-Za-zÁÉÍÓÚÜÑáéíóúüñ][A-Za-zÁÉÍÓÚÜÑáéíóúüñ\s.'-]{1,40})(?=\s+por\s+|\s+en\s+|[!?]|$)",
    re.IGNORECASE,
)
_CURRENCY_PREFIX_REGEX = re.compile(r"(?:\$|cop\s*|col\$\s*)\s*([0-9][0-9.,]*)", re.IGNORECASE)
_CURRENCY_SUFFIX_REGEX = re.compile(r"([0-9][0-9.,]*)\s*(?:pesos|cop|m/cte|moneda)", re.IGNORECASE)
_VERB_AMOUNT_REGEX = re.compile(
    r"\b(?:recibiste|recibio|recibieron|recibido|te\s+envio|te\s+enviaron|te\s+transfirio|te\s+transfirieron|"
    r"te\s+llego|abono|ingreso|transferencia|consignaron|depositaron)\b[^0-9]{0,25}([0-9][0-9.,]*)",
    re.IGNORECASE,
)


def normalize(value: str) -> str:
    text = (value or "").lower()
    decomposed = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", text.replace("\u00a0", " ")).strip()


def normalize_core(value: str) -> str:
    text = normalize(value)
    text = re.sub(r"\b(nequi|daviplata|davivienda|bancolombia|notificacion|mensaje|nuevo)\b", " ", text)
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_source_hint(value: str | None) -> str:
    """Mapea nombres reales de apps iOS/Android o bundle IDs a nequi/daviplata/bancolombia/auto."""
    raw = normalize(str(value or ""))
    if not raw or raw in ("auto", "unknown", "desconocido", "app"):
        return "auto"
    if "daviplata" in raw or "davivienda" in raw:
        return "daviplata"
    if "nequi" in raw:
        return "nequi"
    if "bancolombia" in raw or "sucursal virtual" in raw or "a la mano" in raw:
        return "bancolombia"
    return "auto"


def detect_source(*, text: str, sender: str = "", title: str = "", source_hint: str = "auto") -> str:
    hint = normalize_source_hint(source_hint)
    if hint in SOURCE_LABELS:
        return hint
    haystack = normalize(" ".join(part for part in (sender, title, text) if part))
    detected = normalize_source_hint(haystack)
    return detected if detected in SOURCE_LABELS else "unknown"


def parse_cop(raw: str) -> int | None:
    value = re.sub(r"(cop|pesos|col\$|\$|\s)", "", (raw or "").strip().lower())
    if not value:
        return None
    last_dot = value.rfind(".")
    last_comma = value.rfind(",")
    last_sep = max(last_dot, last_comma)
    integer_part = value
    if last_sep >= 0:
        decimals = value[last_sep + 1 :]
        separator_count = value.count(".") + value.count(",")
        before = value[:last_sep]
        looks_like_decimal = bool(decimals) and len(decimals) <= 2 and (separator_count > 1 or len(before) <= 3)
        if looks_like_decimal:
            integer_part = before
    digits = re.sub(r"[^0-9]", "", integer_part)
    if not digits or len(digits) > 12:
        return None
    amount = int(digits)
    if amount <= 0 or amount > 999_999_999_999:
        return None
    return amount


def extract_amount(normalized_text: str) -> int | None:
    candidates: list[str] = []
    for match in _CURRENCY_PREFIX_REGEX.finditer(normalized_text):
        candidates.append(match.group(1) or "")
    for match in _CURRENCY_SUFFIX_REGEX.finditer(normalized_text):
        candidates.append(match.group(1) or "")
    for match in _VERB_AMOUNT_REGEX.finditer(normalized_text):
        candidates.append(match.group(1) or "")
    for candidate in candidates:
        parsed = parse_cop(candidate)
        if parsed is not None and 1 <= parsed <= 999_999_999_999:
            return parsed
    return None


def extract_sender(original_text: str) -> str | None:
    def evaluate(candidate: str) -> str | None:
        trimmed = re.sub(r"[.,;\-]+$", "", candidate.strip())
        normalized_candidate = normalize(trimmed)
        if len(trimmed) < 2 or normalized_candidate in _SENDER_STOP_WORDS:
            return None
        if re.fullmatch(r"[\d\s]+", normalized_candidate or ""):
            return None
        if any(word in normalized_candidate for word in ("nequi", "daviplata", "bancolombia")):
            return None
        return " ".join(trimmed.split()[:6])

    for match in _SENDER_REGEX.finditer(original_text):
        value = evaluate(match.group(1) or "")
        if value:
            return value
    for match in _FALLBACK_SENDER_REGEX.finditer(original_text):
        value = evaluate(match.group(1) or "")
        if value:
            return value
    return None


def parse_payment_text(
    text: str,
    *,
    source_hint: str = "auto",
    sender: str = "",
    title: str = "",
) -> dict[str, Any]:
    original_text = " ".join(part for part in (text or "", title or "") if part and part.strip())
    normalized = normalize(original_text)
    source = detect_source(text=text or "", sender=sender or "", title=title or "", source_hint=source_hint)

    incoming = [name for name, regex in _INCOMING_RULES if regex.search(normalized)]
    outgoing = [name for name, regex in _OUTGOING_RULES if regex.search(normalized)]
    noisy = [name for name, regex in _NOISY_RULES if regex.search(normalized)]

    amount = extract_amount(normalized)
    sender_name = extract_sender((text or "").strip() or original_text)
    matched = [*incoming, *outgoing, *noisy]

    if noisy and not incoming:
        return {
            "is_payment": False,
            "source": source,
            "source_label": SOURCE_LABELS.get(source, ""),
            "direction": DIRECTION_UNKNOWN,
            "amount_cop": amount,
            "sender_name": sender_name,
            "confidence": 0.05,
            "rule": ",".join(noisy),
            "reason": "Se descartó como posible código de seguridad o promoción.",
            "matched_keywords": matched,
        }

    direction = DIRECTION_UNKNOWN
    if incoming and outgoing:
        has_strong_incoming = any(name in _STRONG_INCOMING_NAMES for name in incoming)
        direction = DIRECTION_AMBIGUOUS if has_strong_incoming else DIRECTION_OUTGOING
    elif incoming:
        direction = DIRECTION_INCOMING
    elif outgoing:
        direction = DIRECTION_OUTGOING

    hint_lower = normalize(sender or "")
    exact_source_hint = bool(hint_lower) and any(word in hint_lower for word in ("nequi", "daviplata", "bancolombia"))
    confidence = 0.0
    if source in SOURCE_LABELS:
        confidence += 0.35 if exact_source_hint else 0.25
    if incoming:
        confidence += 0.3
    if amount is not None:
        confidence += 0.3
    if not outgoing and not noisy:
        confidence += 0.05
    confidence = max(0.0, min(1.0, confidence))

    is_payment = (
        source in SOURCE_LABELS
        and direction == DIRECTION_INCOMING
        and amount is not None
        and amount > 0
        and not noisy
    )
    rules = ",".join([*incoming, *outgoing, *noisy])

    if is_payment:
        amount_label = "$ " + f"{amount:,}".replace(",", ".")
        reason = f"Ingreso detectado en {SOURCE_LABELS[source]} por {amount_label}"
        if sender_name:
            reason += f" · remitente: {sender_name}"
    elif source not in SOURCE_LABELS:
        reason = "No se identificó como Nequi, Daviplata o Bancolombia."
    elif direction == DIRECTION_OUTGOING:
        reason = "Parece una salida o pago realizado, no un ingreso."
    elif direction == DIRECTION_AMBIGUOUS:
        reason = "El texto mezcla indicios de ingreso y egreso; no se registra para evitar falsos positivos."
    elif incoming and amount is None:
        reason = "Se detectó lenguaje de ingreso, pero no un monto válido."
    elif not incoming:
        reason = "No contiene palabras clave de dinero recibido."
    else:
        reason = "No cumple todos los criterios de pago recibido."

    return {
        "is_payment": is_payment,
        "source": source,
        "source_label": SOURCE_LABELS.get(source, ""),
        "direction": direction,
        "amount_cop": amount,
        "sender_name": sender_name,
        "confidence": confidence,
        "rule": rules,
        "reason": reason,
        "matched_keywords": matched,
    }
