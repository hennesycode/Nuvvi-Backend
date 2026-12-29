"""Catálogo y normalización oficial de medios de pago DIAN / UN-ECE 4461 (MATIAS /payment-means)."""
from __future__ import annotations

import re
from typing import Any

# Nombres oficiales en español para medios de pago DIAN (means_payment_id).
# Nunca deben reemplazarse códigos oficiales ni mostrarse números solos como etiqueta.
DIAN_PAYMENT_MEANS_NAMES: dict[str, str] = {
    "1": "Instrumento no definido",
    "2": "Crédito ACH",
    "3": "Débito ACH",
    "4": "Reversión débito de demanda ACH",
    "5": "Reversión crédito de demanda ACH",
    "6": "Crédito de demanda ACH",
    "7": "Débito de demanda ACH",
    "8": "Mantener",
    "9": "Clearing nacional o regional",
    "10": "Efectivo",
    "11": "Reversión crédito de ahorro",
    "12": "Reversión débito de ahorro",
    "13": "Crédito de ahorro",
    "14": "Débito de ahorro",
    "15": "Bookentry crédito",
    "16": "Bookentry débito",
    "17": "Concentración de demanda en efectivo / Desembolso crédito (CCD)",
    "18": "Concentración de demanda en efectivo / Desembolso débito (CCD)",
    "19": "Crédito pago corporativo (CTP)",
    "20": "Cheque",
    "21": "Proyecto bancario",
    "22": "Proyecto bancario certificado",
    "23": "Cheque bancario",
    "24": "Nota cambiaria esperando aceptación",
    "25": "Cheque certificado",
    "26": "Cheque local",
    "27": "Débito pago corporativo (CTP)",
    "28": "Crédito intercambio corporativo (CTX)",
    "29": "Débito intercambio corporativo (CTX)",
    "30": "Transferencia crédito",
    "31": "Transferencia débito",
    "32": "Concentración de demanda en efectivo / Desembolso crédito plus (CCD+)",
    "33": "Concentración de demanda en efectivo / Desembolso débito plus (CCD+)",
    "34": "Pago y depósito preacordado (PPD)",
    "35": "Concentración de ahorro / Desembolso crédito (CCD)",
    "36": "Concentración de ahorro / Desembolso débito (CCD)",
    "37": "Pago corporativo de ahorro crédito (CTP)",
    "38": "Pago corporativo de ahorro débito (CTP)",
    "39": "Crédito intercambio corporativo de ahorro (CTX)",
    "40": "Débito intercambio corporativo de ahorro (CTX)",
    "41": "Concentración de ahorro / Desembolso crédito plus (CCD+)",
    "42": "Consignación bancaria",
    "43": "Concentración de ahorro / Desembolso débito plus (CCD+)",
    "44": "Nota cambiaria",
    "45": "Transferencia crédito bancaria",
    "46": "Transferencia débito interbancario",
    "47": "Transferencia débito bancaria",
    "48": "Tarjeta de crédito",
    "49": "Tarjeta débito",
    "50": "Postgiro",
    "51": "Telex estándar bancario",
    "52": "Pago comercial urgente",
    "53": "Pago tesorería urgente",
    "60": "Nota promisoria",
    "61": "Nota promisoria firmada por el acreedor",
    "62": "Nota promisoria firmada por el acreedor, avalada por el banco",
    "63": "Nota promisoria firmada por el acreedor, avalada por un tercero",
    "64": "Nota promisoria firmada por el banco",
    "65": "Nota promisoria firmada por el banco y avalada por otro banco",
    "66": "Nota promisoria firmada",
    "67": "Nota promisoria firmada por un tercero y avalada por un banco",
    "70": "Retiro de nota por el acreedor",
    "71": "Bonos",
    "72": "Vales",
    "74": "Retiro de nota por el acreedor sobre un banco",
    "75": "Retiro de nota por el acreedor, avalada por otro banco",
    "76": "Retiro de nota por el acreedor, avalada por un tercero",
    "77": "Retiro de nota por el acreedor sobre un tercero",
    "78": "Retiro de nota por el acreedor sobre un tercero avalada por un banco",
    "91": "Nota bancaria transferible",
    "92": "Cheque local transferible",
    "93": "Giro referenciado",
    "94": "Giro urgente",
    "95": "Giro formato abierto",
    "96": "Método de pago solicitado no usado",
    "97": "Clearing entre partners",
    "ZZZ": "Acuerdo mutuo",
}

PRIORITY_PAYMENT_MEANS = (10, 47, 49, 48, 42, 20, 30, 31, 1)

_PLACEHOLDER_RE = re.compile(r"^(?:c[oó]digo|medio(?:\s+de\s+pago)?|id)\s*[:#-]?\s*[0-9a-zA-Z_-]+$", re.IGNORECASE)


def is_meaningful_payment_mean_label(raw: Any) -> bool:
    text = str(raw or "").strip()
    if not text:
        return False
    if text.isdigit():
        return False
    if _PLACEHOLDER_RE.match(text):
        return False
    return True


def resolve_payment_mean_name(means_id: Any, raw_name: Any = "", code: Any = None) -> str:
    """Devuelve un nombre legible en español para un medio de pago fiscal (nunca solo números)."""
    if is_meaningful_payment_mean_label(raw_name):
        return str(raw_name).strip()
    for candidate in (code, means_id):
        key = str(candidate or "").strip().upper()
        if key in DIAN_PAYMENT_MEANS_NAMES:
            return DIAN_PAYMENT_MEANS_NAMES[key]
        if key.isdigit():
            norm_key = str(int(key))
            if norm_key in DIAN_PAYMENT_MEANS_NAMES:
                return DIAN_PAYMENT_MEANS_NAMES[norm_key]
    return ""


def normalize_payment_means_catalog(rows: list[Any] | None) -> list[dict[str, Any]]:
    """Normaliza la respuesta de GET /payment-means eliminando duplicados y etiquetas numéricas."""
    items = rows or []
    seen_ids: set[str] = set()
    normalized: list[dict[str, Any]] = []

    for row in items:
        if not isinstance(row, dict):
            continue
        raw_id = row.get("id") if row.get("id") not in (None, "") else row.get("code")
        if raw_id in (None, ""):
            continue
        id_str = str(raw_id).strip()
        if id_str in seen_ids:
            continue
        code_str = str(row.get("code") or id_str).strip()
        raw_label = (
            row.get("name_means_payment")
            or row.get("means_payment")
            or row.get("name_payment")
            or row.get("name")
            or row.get("description")
            or row.get("label")
            or ""
        )
        name = resolve_payment_mean_name(id_str, raw_label, code=code_str)
        if not name:
            continue
        seen_ids.add(id_str)
        entry = dict(row)
        entry["id"] = int(id_str) if id_str.isdigit() else id_str
        entry["code"] = code_str
        entry["name"] = name
        normalized.append(entry)

    def _sort_key(item: dict[str, Any]) -> tuple[int, int, str]:
        try:
            num = int(item["id"])
        except (TypeError, ValueError):
            num = -1
        if num in PRIORITY_PAYMENT_MEANS:
            return (0, PRIORITY_PAYMENT_MEANS.index(num), str(item["name"]).lower())
        return (1, 0, str(item["name"]).lower())

    normalized.sort(key=_sort_key)
    return normalized
