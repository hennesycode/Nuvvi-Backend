"""Generación de anuncios de voz neuronales en español para NuvviPay (caché efímero 30 min)."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from concurrent.futures import ThreadPoolExecutor

from django.core.cache import cache

logger = logging.getLogger("django")

DEFAULT_VOICE = "es-CO-SalomeNeural"
DEFAULT_RATE = "+4%"
VOICE_CACHE_TTL_SECONDS = 60 * 30  # 30 minutos; se elimina automáticamente del caché en memoria.
VOICE_MAX_TEXT_LENGTH = 280
VOICE_TIMEOUT_SECONDS = 12.0

# Voces neuronales verificadas contra edge_tts.list_voices().
VOICE_CATALOG: list[dict[str, str]] = [
    # Mujeres
    {
        "id": "es-CO-SalomeNeural",
        "name": "Salomé",
        "label": "Salomé · Colombia (Femenina)",
        "country": "Colombia",
        "locale": "es-CO",
        "gender": "female",
        "description": "Cálida, natural y cercana. Ideal para comercios en Colombia.",
    },
    {
        "id": "es-MX-DaliaNeural",
        "name": "Dalia",
        "label": "Dalia · México (Femenina)",
        "country": "México",
        "locale": "es-MX",
        "gender": "female",
        "description": "Voz neutra y muy clara para anuncios de caja.",
    },
    {
        "id": "es-US-PalomaNeural",
        "name": "Paloma",
        "label": "Paloma · Latam (Femenina)",
        "country": "EE. UU. / Latam",
        "locale": "es-US",
        "gender": "female",
        "description": "Tono ejecutivo latinoamericano, dicción muy limpia.",
    },
    {
        "id": "es-VE-PaolaNeural",
        "name": "Paola",
        "label": "Paola · Venezuela (Femenina)",
        "country": "Venezuela",
        "locale": "es-VE",
        "gender": "female",
        "description": "Fluida y amable, acento caribeño suave.",
    },
    {
        "id": "es-AR-ElenaNeural",
        "name": "Elena",
        "label": "Elena · Argentina (Femenina)",
        "country": "Argentina",
        "locale": "es-AR",
        "gender": "female",
        "description": "Expresiva y nítida, muy natural en montos.",
    },
    {
        "id": "es-ES-ElviraNeural",
        "name": "Elvira",
        "label": "Elvira · España (Femenina)",
        "country": "España",
        "locale": "es-ES",
        "gender": "female",
        "description": "Profesional y equilibrada, estilo asistente.",
    },
    # Hombres
    {
        "id": "es-CO-GonzaloNeural",
        "name": "Gonzalo",
        "label": "Gonzalo · Colombia (Masculina)",
        "country": "Colombia",
        "locale": "es-CO",
        "gender": "male",
        "description": "Clara, firme y natural. Acento colombiano.",
    },
    {
        "id": "es-MX-JorgeNeural",
        "name": "Jorge",
        "label": "Jorge · México (Masculina)",
        "country": "México",
        "locale": "es-MX",
        "gender": "male",
        "description": "Voz grave neutra latinoamericana, muy inteligible.",
    },
    {
        "id": "es-US-AlonsoNeural",
        "name": "Alonso",
        "label": "Alonso · Latam (Masculina)",
        "country": "EE. UU. / Latam",
        "locale": "es-US",
        "gender": "male",
        "description": "Tono comercial moderno y preciso.",
    },
    {
        "id": "es-VE-SebastianNeural",
        "name": "Sebastián",
        "label": "Sebastián · Venezuela (Masculina)",
        "country": "Venezuela",
        "locale": "es-VE",
        "gender": "male",
        "description": "Cercana y dinámica, ideal para alertas rápidas.",
    },
    {
        "id": "es-AR-TomasNeural",
        "name": "Tomás",
        "label": "Tomás · Argentina (Masculina)",
        "country": "Argentina",
        "locale": "es-AR",
        "gender": "male",
        "description": "Natural y serena, excelente articulación.",
    },
    {
        "id": "es-ES-AlvaroNeural",
        "name": "Álvaro",
        "label": "Álvaro · España (Masculina)",
        "country": "España",
        "locale": "es-ES",
        "gender": "male",
        "description": "Formal y precisa, estilo locutor.",
    },
]
VOICE_IDS = frozenset(item["id"] for item in VOICE_CATALOG)

_SOURCE_SPOKEN_LABELS = {
    "nequi": "Nequi",
    "daviplata": "Daviplata",
    "bancolombia": "Bancolombia",
}

_UNITS = (
    "",
    "uno",
    "dos",
    "tres",
    "cuatro",
    "cinco",
    "seis",
    "siete",
    "ocho",
    "nueve",
)
_TEENS = {
    10: "diez",
    11: "once",
    12: "doce",
    13: "trece",
    14: "catorce",
    15: "quince",
    16: "dieciséis",
    17: "diecisiete",
    18: "dieciocho",
    19: "diecinueve",
    20: "veinte",
    21: "veintiuno",
    22: "veintidós",
    23: "veintitrés",
    24: "veinticuatro",
    25: "veinticinco",
    26: "veintiséis",
    27: "veintisiete",
    28: "veintiocho",
    29: "veintinueve",
}
_TENS = (
    "",
    "diez",
    "veinte",
    "treinta",
    "cuarenta",
    "cincuenta",
    "sesenta",
    "setenta",
    "ochenta",
    "noventa",
)
_HUNDREDS = (
    "",
    "ciento",
    "doscientos",
    "trescientos",
    "cuatrocientos",
    "quinientos",
    "seiscientos",
    "setecientos",
    "ochocientos",
    "novecientos",
)


class VoiceSynthesisError(Exception):
    """Error al sintetizar audio neuronal de anuncio."""


def _apocopate_uno(text: str) -> str:
    if text == "uno":
        return "un"
    if text.endswith(" veintiuno"):
        return text[:-9] + "veintiún"
    if text == "veintiuno":
        return "veintiún"
    if text.endswith(" uno"):
        return text[:-3] + "un"
    return text


def _three_digits_to_words(n: int) -> str:
    if n <= 0:
        return ""
    if n == 100:
        return "cien"
    parts: list[str] = []
    hundreds, rest = divmod(n, 100)
    if hundreds:
        parts.append(_HUNDREDS[hundreds])
    if rest in _TEENS:
        parts.append(_TEENS[rest])
    elif rest > 0:
        tens, units = divmod(rest, 10)
        if tens and units:
            parts.append(f"{_TENS[tens]} y {_UNITS[units]}")
        elif tens:
            parts.append(_TENS[tens])
        else:
            parts.append(_UNITS[units])
    return " ".join(parts)


def number_to_spanish_words(value: int) -> str:
    """Convierte un entero COP (0..999_999_999_999) a palabras naturales en español."""
    n = int(value)
    if n == 0:
        return "cero"
    if n < 0:
        return f"menos {number_to_spanish_words(-n)}"

    chunks: list[str] = []
    billions, rem = divmod(n, 1_000_000_000)
    if billions:
        if billions == 1:
            chunks.append("mil millones")
        else:
            chunks.append(f"{_apocopate_uno(_three_digits_to_words(billions))} mil millones")

    millions, rem = divmod(rem, 1_000_000)
    if millions:
        if millions == 1:
            chunks.append("un millón")
        else:
            chunks.append(f"{_apocopate_uno(_three_digits_to_words(millions))} millones")

    thousands, units = divmod(rem, 1_000)
    if thousands:
        if thousands == 1:
            chunks.append("mil")
        else:
            chunks.append(f"{_apocopate_uno(_three_digits_to_words(thousands))} mil")

    if units:
        chunks.append(_three_digits_to_words(units))

    return " ".join(chunks).strip()


def format_cop_spoken(amount_cop: int) -> str:
    """Formatea un monto COP para pronunciación impecable (ej: 'diez mil pesos')."""
    amount = max(0, int(amount_cop))
    if amount == 1:
        return "un peso"
    words = _apocopate_uno(number_to_spanish_words(amount))
    if amount >= 1_000_000 and amount % 1_000_000 == 0:
        return f"{words} de pesos"
    return f"{words} pesos"


def clean_device_label(name: str | None) -> str:
    """Sanea el nombre del dispositivo para evitar lecturas largas o ruidosas."""
    raw = re.sub(r"[\r\n\t]+", " ", str(name or "")).strip()
    raw = re.sub(r"\s+", " ", raw)
    if not raw or raw.lower().startswith("auto-"):
        return ""
    return raw[:48].strip()


def resolve_voice(voice_id: str | None) -> str:
    candidate = (voice_id or "").strip()
    return candidate if candidate in VOICE_IDS else DEFAULT_VOICE


def build_payment_announcement_text(
    *,
    amount_cop: int,
    device_name: str = "",
    source: str = "",
) -> str:
    """Construye la frase profesional hablada para un pago recibido."""
    amount_spoken = format_cop_spoken(amount_cop)
    device = clean_device_label(device_name)
    source_label = _SOURCE_SPOKEN_LABELS.get((source or "").strip().lower(), "")

    if device:
        phrase = f"Recibiste desde el dispositivo {device}, {amount_spoken}"
    else:
        phrase = f"Recibiste {amount_spoken}"
    if source_label:
        phrase = f"{phrase}, por {source_label}"
    phrase = f"{phrase}."
    return phrase[:VOICE_MAX_TEXT_LENGTH]


def _voice_cache_key(voice: str, rate: str, text: str) -> str:
    digest = hashlib.sha256(f"{voice}|{rate}|{text}".encode("utf-8")).hexdigest()
    return f"nuvvipay:voice:mp3:{digest}"


async def _edge_tts_collect_bytes(text: str, *, voice: str, rate: str) -> bytes:
    import edge_tts

    communicator = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    chunks: list[bytes] = []
    async for chunk in communicator.stream():
        if chunk.get("type") == "audio" and chunk.get("data"):
            chunks.append(chunk["data"])
    return b"".join(chunks)


def _run_coroutine(coro, timeout_seconds: float) -> bytes:
    async def _runner():
        return await asyncio.wait_for(coro, timeout=timeout_seconds)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_runner())
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(_runner())).result(timeout=timeout_seconds + 2.0)


def synthesize_speech_mp3(
    text: str,
    *,
    voice: str = DEFAULT_VOICE,
    rate: str = DEFAULT_RATE,
    timeout_seconds: float = VOICE_TIMEOUT_SECONDS,
) -> bytes:
    """Sintetiza MP3 con voz neuronal y caché efímero en memoria por 30 minutos."""
    clean_text = re.sub(r"\s+", " ", (text or "").strip())[:VOICE_MAX_TEXT_LENGTH]
    if not clean_text:
        raise VoiceSynthesisError("El texto del anuncio está vacío.")
    resolved_voice = resolve_voice(voice)
    cache_key = _voice_cache_key(resolved_voice, rate, clean_text)
    cached = cache.get(cache_key)
    if isinstance(cached, (bytes, bytearray)) and len(cached) > 0:
        return bytes(cached)

    try:
        audio_bytes = _run_coroutine(
            _edge_tts_collect_bytes(clean_text, voice=resolved_voice, rate=rate),
            timeout_seconds,
        )
    except Exception as exc:
        logger.warning("NUVVIPAY: fallo la sintesis de voz (%s): %s", resolved_voice, exc)
        raise VoiceSynthesisError("No se pudo generar el audio en este momento.") from exc

    if not audio_bytes:
        raise VoiceSynthesisError("El proveedor de voz devolvió un audio vacío.")

    cache.set(cache_key, audio_bytes, timeout=VOICE_CACHE_TTL_SECONDS)
    return audio_bytes
