"""Reglas de dominio de productos, variantes y precios (Fase 03.3.2).

Se mantienen fuera de modelos y serializadores para que cualquier vía de escritura
(API, servicios, scripts o pruebas) utilice exactamente los mismos cálculos. Todo el
dinero se maneja con ``Decimal`` y redondeo ``ROUND_HALF_UP`` a 4 decimales; nunca
con ``float``.
"""
import re
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError

MONEY_QUANT = Decimal("0.0001")
HUNDRED = Decimal("100")
ONE = Decimal("1")

SKU_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9._-]{0,59}$")
BARCODE_PATTERN = re.compile(r"^[A-Za-z0-9._-]{4,64}$")

MAX_VARIANTS = 500

# Roles que pueden ver costos y rentabilidad del inventario.
COST_VISIBLE_ROLES = frozenset({"owner", "admin", "warehouse", "accountant"})


def q4(value):
    """Cuantiza un valor monetario o porcentual a 4 decimales, medio hacia arriba."""
    return Decimal(value).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def normalize_sku(value):
    """Normaliza un SKU manual: sin espacios y en mayúsculas."""
    return str(value or "").strip().upper()


def is_valid_sku(value):
    return bool(SKU_PATTERN.fullmatch(value or ""))


def format_sku(prefix, number):
    """Formato ``PREFIX-000001`` con un mínimo de seis dígitos."""
    prefix = (prefix or "PRD").strip().upper() or "PRD"
    return f"{prefix}-{int(number):06d}"


def normalize_barcode(value):
    return str(value or "").strip()


def is_valid_barcode(value):
    return bool(BARCODE_PATTERN.fullmatch(value or ""))


def build_combination_key(value_ids):
    """Clave ordenada y estable de IDs de valores de atributo (única por producto)."""
    return "-".join(str(value_id) for value_id in sorted(int(v) for v in value_ids))


def allowed_roles_can_view_costs(role):
    return role in COST_VISIBLE_ROLES


def tax_percentage_sum(taxes):
    """Suma de tarifas (porcentaje) expresadas como ``rate`` entero de porcentaje."""
    total = Decimal("0")
    for tax in taxes:
        total += Decimal(tax["rate"])
    return total


def tax_fixed_sum(taxes):
    total = Decimal("0")
    for tax in taxes:
        total += Decimal(tax.get("fixed_amount") or 0)
    return total


def _rate_factor(percent_total):
    return ONE + (Decimal(percent_total) / HUNDRED)


def compute_variant_prices(*, cost, price_mode, price_value, price_includes_tax, taxes):
    """Calcula base, precio final, impuesto y porcentajes de una variante.

    ``taxes`` es una lista de dicts con ``rate`` (porcentaje, ej. ``19``) y
    ``fixed_amount`` (valor fijo por unidad). Devuelve ``Decimal`` cuantizados.
    """
    cost = q4(cost or 0)
    price_value = q4(price_value or 0)
    if cost < 0:
        raise ValidationError({"cost": "El costo no puede ser negativo."})
    if price_value < 0:
        raise ValidationError({"price_value": "El precio o porcentaje no puede ser negativo."})

    rate_total = tax_percentage_sum(taxes)
    fixed_total = tax_fixed_sum(taxes)
    factor = _rate_factor(rate_total)

    if price_mode == "direct":
        if price_includes_tax:
            net = price_value - fixed_total
            if net < 0:
                raise ValidationError(
                    {"price_value": "El precio con impuesto incluido es menor que los valores fijos."}
                )
            base = q4(net / factor)
        else:
            base = q4(price_value)
        final = q4(base * factor + fixed_total)
        tax_amount = q4(final - base)
        margin_percent = q4((base - cost) / base * HUNDRED) if base > 0 else None
        markup_percent = q4((base - cost) / cost * HUNDRED) if cost > 0 else None
    elif price_mode == "markup":
        if price_value >= Decimal("100000"):
            raise ValidationError({"price_value": "El porcentaje de recargo es demasiado alto."})
        markup_percent = q4(price_value)
        base = q4(cost * (ONE + markup_percent / HUNDRED))
        final = q4(base * factor + fixed_total)
        tax_amount = q4(final - base)
        margin_percent = q4((base - cost) / base * HUNDRED) if base > 0 else None
    elif price_mode == "margin":
        margin_value = price_value
        if margin_value >= HUNDRED:
            raise ValidationError({"price_value": "El margen debe ser menor que 100%."})
        margin_percent = q4(margin_value)
        base = q4(cost / (ONE - margin_value / HUNDRED))
        final = q4(base * factor + fixed_total)
        tax_amount = q4(final - base)
        markup_percent = q4((base - cost) / cost * HUNDRED) if cost > 0 else None
    else:
        raise ValidationError({"price_mode": "Modo de precio no válido."})

    return {
        "cost": cost,
        "base_price": q4(base),
        "final_price": q4(final),
        "tax_amount": q4(tax_amount),
        "margin_percent": margin_percent,
        "markup_percent": markup_percent,
    }


def reprice_existing_variant(variant, taxes):
    """Recalcula una variante ya guardada cuando cambian los impuestos del producto.

    ``direct`` reutiliza la entrada original: la base si el precio no incluye
    impuesto, o el precio final anterior si lo incluía. ``markup`` y ``margin``
    recalculan la base desde el costo y el porcentaje persistido.
    """
    if variant.price_mode == "margin":
        price_value = variant.margin_percent or 0
    elif variant.price_mode == "markup":
        price_value = variant.markup_percent or 0
    elif variant.price_includes_tax:
        price_value = variant.final_price
    else:
        price_value = variant.base_price
    return compute_variant_prices(
        cost=variant.cost,
        price_mode=variant.price_mode,
        price_value=price_value,
        price_includes_tax=variant.price_includes_tax,
        taxes=taxes,
    )


def taxes_snapshot(taxes):
    """Snapshot serializable de los impuestos aplicados a un precio histórico."""
    return [
        {
            "tax_id": str(tax["tax_id"]),
            "code": str(tax.get("code") or ""),
            "name": str(tax.get("name") or ""),
            "rate": str(q4(tax.get("rate") or 0)),
            "fixed_amount": str(q4(tax.get("fixed_amount") or 0)),
        }
        for tax in taxes
    ]
