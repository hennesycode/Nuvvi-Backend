"""Motor monetario de facturación.

Fuente de verdad: backend. Aritmética entera en centavos para que frontend y
backend produzcan exactamente los mismos resultados (redondeo HALF_UP).

Contrato MATIAS verificado:
- Descuentos por línea en ``allowance_charges`` y reducen la base del impuesto.
- ``line_extension_amount`` = precio × cantidad − descuentos (+ cargos).
- ``tax_exclusive_amount`` = suma de bases gravables (no la suma de todas las
  líneas cuando existen productos exentos/excluidos), según el ejemplo oficial
  de factura con impuestos, cargos y descuentos.
- ``tax_inclusive_amount`` = subtotal neto + impuestos.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

MONEY = Decimal("0.01")
PRICE = Decimal("0.0001")
QUANTITY = Decimal("0.001")

LINE_KIND_PERCENT = "percent"
LINE_KIND_FIXED = "fixed"
MAX_LINES = 200


class MoneyError(ValueError):
    """Error de cálculo o validación monetaria."""


def _decimal(value, field="valor") -> Decimal:
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value if value not in (None, "") else "0"))
    except (InvalidOperation, ValueError):
        raise MoneyError(f"El {field} no es un número válido.")


def _scaled_int(value: Decimal, scale: int) -> int:
    return int((value * scale).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _div_half_up(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise MoneyError("Divisor inválido en el cálculo monetario.")
    if numerator < 0:
        raise MoneyError("Los importes no pueden ser negativos.")
    return (numerator + denominator // 2) // denominator


def to_money(value) -> Decimal:
    return _decimal(value).quantize(MONEY, rounding=ROUND_HALF_UP)


def to_price(value) -> Decimal:
    return _decimal(value).quantize(PRICE, rounding=ROUND_HALF_UP)


def _rate_bp(rate) -> int:
    value = _decimal(rate, "porcentaje de impuesto")
    if value < 0 or value > 100:
        raise MoneyError("El porcentaje de impuesto debe estar entre 0 y 100.")
    return _scaled_int(value, 100)


def _percent_bp(value, field="porcentaje") -> int:
    percent = _decimal(value, field)
    if percent < 0 or percent > 100:
        raise MoneyError("El porcentaje de descuento debe estar entre 0 y 100.")
    return _scaled_int(percent, 100)


def _normalize_taxes(taxes):
    normalized = []
    for tax in taxes or []:
        rate = _decimal(tax.get("rate", 0), "porcentaje de impuesto")
        fixed = _decimal(tax.get("fixed_amount", 0), "impuesto fijo")
        if rate < 0 or fixed < 0:
            raise MoneyError("Los impuestos no pueden ser negativos.")
        kind = LINE_KIND_FIXED if fixed > 0 else LINE_KIND_PERCENT
        normalized.append(
            {
                "tax_id": str(tax.get("tax_id") or "").strip(),
                "code": str(tax.get("code") or "").strip(),
                "name": str(tax.get("name") or "Impuesto").strip(),
                "rate": rate,
                "fixed_amount": fixed,
                "kind": kind,
            }
        )
    return normalized


def compute_document(lines, global_discount=None):
    """Calcula líneas y totales. Recibe datos comerciales, no importes confiables."""
    if not lines:
        raise MoneyError("Agrega al menos un producto a la factura.")
    if len(lines) > MAX_LINES:
        raise MoneyError(f"La factura admite máximo {MAX_LINES} líneas.")

    prepared = []
    for index, raw in enumerate(lines):
        quantity = _decimal(raw.get("quantity"), "cantidad")
        if quantity <= 0:
            raise MoneyError("La cantidad debe ser mayor que cero.")
        quantity = quantity.quantize(QUANTITY, rounding=ROUND_HALF_UP)
        if quantity <= 0:
            raise MoneyError("La cantidad debe ser al menos 0.001.")
        unit_price = _decimal(raw.get("unit_price"), "precio unitario")
        if unit_price < 0:
            raise MoneyError("El precio unitario no puede ser negativo.")
        unit_price = unit_price.quantize(PRICE, rounding=ROUND_HALF_UP)
        taxes = _normalize_taxes(raw.get("taxes"))
        includes_tax = bool(raw.get("price_includes_tax"))
        tax_behavior = str(raw.get("tax_behavior") or "taxed")

        qty_milli = _scaled_int(quantity, 1000)
        price_micro = _scaled_int(unit_price, 10000)
        percent_bp = sum(_rate_bp(t["rate"]) for t in taxes if t["kind"] == LINE_KIND_PERCENT)
        fixed_micro = sum(_scaled_int(t["fixed_amount"], 10000) for t in taxes if t["kind"] == LINE_KIND_FIXED)

        if includes_tax and taxes:
            base_micro = max(price_micro - fixed_micro, 0)
            net_micro = _div_half_up(base_micro * 10000, 10000 + percent_bp)
        else:
            net_micro = price_micro
        gross_cents = _div_half_up(net_micro * qty_milli, 100000)

        discount_type = str(raw.get("discount_type") or "").strip()
        discount_value = _decimal(raw.get("discount_value", 0), "descuento")
        if discount_type == "percent":
            discount_cents = _div_half_up(gross_cents * _percent_bp(discount_value, "descuento"), 10000)
        elif discount_type == "amount":
            discount_cents = _scaled_int(discount_value, 100)
        elif discount_type:
            raise MoneyError("El tipo de descuento debe ser porcentaje o valor.")
        else:
            discount_cents = 0
        if discount_cents < 0:
            raise MoneyError("El descuento no puede ser negativo.")
        if discount_cents > gross_cents:
            raise MoneyError("El descuento no puede superar el valor de la línea.")

        prepared.append(
            {
                "index": index,
                "quantity": quantity,
                "unit_price": unit_price,
                "net_unit_micro": net_micro,
                "qty_milli": qty_milli,
                "gross_cents": gross_cents,
                "discount_cents": discount_cents,
                "discount_type": discount_type,
                "discount_value": discount_value,
                "price_includes_tax": includes_tax,
                "tax_behavior": tax_behavior,
                "taxes": taxes,
            }
        )

    net_before_global = [line["gross_cents"] - line["discount_cents"] for line in prepared]
    eligible = [i for i, value in enumerate(net_before_global) if value > 0]
    total_before = sum(net_before_global[i] for i in eligible)

    global_type = str((global_discount or {}).get("type") or "").strip()
    global_value = _decimal((global_discount or {}).get("value", 0), "descuento general")
    if global_type == "percent":
        global_cents = _div_half_up(total_before * _percent_bp(global_value, "descuento general"), 10000)
    elif global_type == "amount":
        global_cents = _scaled_int(global_value, 100)
    elif global_type:
        raise MoneyError("El descuento general debe ser porcentaje o valor.")
    else:
        global_cents = 0
    if global_cents < 0:
        raise MoneyError("El descuento general no puede ser negativo.")
    if global_cents > total_before:
        raise MoneyError("El descuento general no puede superar el subtotal neto.")
    shares = _allocate(global_cents, [net_before_global[i] for i in eligible], eligible, len(prepared))

    result_lines = []
    tax_groups = defaultdict(lambda: {"taxable_base": 0, "amount": 0, "rate": Decimal("0"), "kind": LINE_KIND_PERCENT})
    subtotal_gross = 0
    line_discount_total = 0
    global_total = 0
    subtotal_net = 0
    tax_exclusive = 0
    tax_total = 0
    total = 0

    for line in prepared:
        index = line["index"]
        discount_cents = line["discount_cents"]
        global_share = shares.get(index, 0)
        net_cents = line["gross_cents"] - discount_cents - global_share
        if net_cents < 0:
            raise MoneyError("El descuento supera el valor neto de la línea.")

        line_taxes = []
        line_tax_total = 0
        for tax in line["taxes"]:
            if tax["kind"] == LINE_KIND_FIXED:
                amount = _div_half_up(_scaled_int(tax["fixed_amount"], 10000) * line["qty_milli"], 100000)
                taxable = 0
            else:
                rate_bp = _rate_bp(tax["rate"])
                amount = _div_half_up(net_cents * rate_bp, 10000)
                taxable = net_cents
            line_taxes.append(
                {
                    "tax_id": tax["tax_id"],
                    "code": tax["code"],
                    "name": tax["name"],
                    "rate": tax["rate"],
                    "kind": tax["kind"],
                    "taxable_base": _cents(taxable),
                    "amount": _cents(amount),
                    "per_unit_amount": tax["fixed_amount"] if tax["kind"] == LINE_KIND_FIXED else Decimal("0"),
                }
            )
            line_tax_total += amount
            key = (tax["tax_id"], str(tax["rate"]), tax["kind"])
            group = tax_groups[key]
            group["name"] = tax["name"]
            group["code"] = tax["code"]
            group["rate"] = tax["rate"]
            group["kind"] = tax["kind"]
            group["taxable_base"] += taxable
            group["amount"] += amount

        line_net = net_cents
        line_total = net_cents + line_tax_total
        if line_taxes:
            tax_exclusive += line_net

        subtotal_gross += line["gross_cents"]
        line_discount_total += discount_cents
        global_total += global_share
        subtotal_net += line_net
        tax_total += line_tax_total
        total += line_total

        result_lines.append(
            {
                "quantity": line["quantity"],
                "unit_price": line["unit_price"],
                "net_unit_price": _micro(line["net_unit_micro"]),
                "price_includes_tax": line["price_includes_tax"],
                "gross_amount": _cents(line["gross_cents"]),
                "discount_type": line["discount_type"],
                "discount_value": line["discount_value"],
                "discount_amount": _cents(discount_cents),
                "global_discount_amount": _cents(global_share),
                "net_amount": _cents(line_net),
                "tax_amount": _cents(line_tax_total),
                "total": _cents(line_total),
                "taxes": line_taxes,
                "tax_behavior": line["tax_behavior"],
                "has_taxes": bool(line_taxes),
            }
        )

    grouped = []
    for key, group in tax_groups.items():
        grouped.append(
            {
                "tax_id": key[0],
                "code": group.get("code", ""),
                "name": group.get("name", ""),
                "rate": group["rate"],
                "kind": group["kind"],
                "taxable_base": _cents(group["taxable_base"]),
                "amount": _cents(group["amount"]),
            }
        )

    return {
        "lines": result_lines,
        "subtotal_gross": _cents(subtotal_gross),
        "line_discount_total": _cents(line_discount_total),
        "global_discount_total": _cents(global_total),
        "subtotal_net": _cents(subtotal_net),
        "tax_total": _cents(tax_total),
        "total": _cents(total),
        "tax_exclusive_amount": _cents(tax_exclusive),
        "tax_inclusive_amount": _cents(subtotal_net + tax_total),
        "payable_amount": _cents(total),
        "tax_groups": grouped,
        "global_discount_input": {"type": global_type, "value": global_value},
    }


def _allocate(total_cents: int, weights, eligible_indexes, size: int):
    """Reparte un descuento global en centavos con el método del mayor residuo."""
    shares = {i: 0 for i in range(size)}
    if total_cents <= 0:
        return shares
    weight_total = sum(weights)
    if weight_total <= 0:
        raise MoneyError("No hay base para distribuir el descuento general.")
    remainders = []
    assigned = 0
    for position, weight in enumerate(weights):
        index = eligible_indexes[position]
        exact = total_cents * weight
        base, remainder = divmod(exact, weight_total)
        shares[index] = base
        assigned += base
        remainders.append((remainder, weight, index))
    leftover = total_cents - assigned
    remainders.sort(key=lambda item: (-item[0], -item[1], item[2]))
    for position in range(leftover):
        shares[remainders[position % len(remainders)][2]] += 1
    return shares


def _cents(value: int) -> Decimal:
    return (Decimal(value) / 100).quantize(MONEY, rounding=ROUND_HALF_UP)


def _micro(value: int) -> Decimal:
    return (Decimal(value) / 10000).quantize(PRICE, rounding=ROUND_HALF_UP)


def build_matias_money(result, sources):
    """Adapta el cálculo interno a las estructuras documentadas de MATIAS (sin emitir)."""
    lines = []
    for line, source in zip(result["lines"], sources):
        allowance = []
        if line["discount_amount"] > 0:
            allowance.append(
                {
                    "amount": f"{line['discount_amount']:.2f}",
                    "base_amount": f"{line['gross_amount']:.2f}",
                    "charge_indicator": False,
                    "allowance_charge_reason": source.get("discount_reason") or "Descuento comercial",
                }
            )
        if line["global_discount_amount"] > 0:
            allowance.append(
                {
                    "amount": f"{line['global_discount_amount']:.2f}",
                    "base_amount": f"{line['gross_amount'] - line['discount_amount']:.2f}",
                    "charge_indicator": False,
                    "allowance_charge_reason": "Descuento general distribuido",
                }
            )
        tax_totals = []
        for tax in line["taxes"]:
            if tax["kind"] == LINE_KIND_FIXED:
                tax_totals.append(
                    {
                        "tax_id": tax["tax_id"],
                        "tax_amount": f"{tax['amount']:.2f}",
                        "taxable_amount": "0.00",
                        "percent": "0.00",
                        "per_unit_amount": f"{tax['per_unit_amount']:.4f}",
                        "base_unit_measure": f"{line['quantity']:f}",
                    }
                )
            else:
                tax_totals.append(
                    {
                        "tax_id": tax["tax_id"],
                        "tax_amount": f"{tax['amount']:.2f}",
                        "taxable_amount": f"{tax['taxable_base']:.2f}",
                        "percent": f"{tax['rate']:.2f}" if tax["rate"] == tax["rate"].quantize(Decimal("0.01")) else f"{tax['rate']:.4f}",
                    }
                )
        item = {
            "invoiced_quantity": f"{line['quantity']:f}",
            "base_quantity": f"{line['quantity']:f}",
            "price_amount": f"{line['net_unit_price']:.4f}",
            "line_extension_amount": f"{line['net_amount']:.2f}",
            "description": source.get("description") or source.get("product_name") or "",
            "code": source.get("variant_sku") or source.get("product_name") or "ITEM",
            "quantity_units_id": source.get("unit_code") or "",
            "type_item_identifications_id": source.get("type_item_identifications_id") or "4",
            "reference_price_id": source.get("reference_price_id") or "1",
            "free_of_charge_indicator": False,
        }
        if allowance:
            item["allowance_charges"] = allowance
        if tax_totals:
            item["tax_totals"] = tax_totals
        lines.append(item)

    document_taxes = [
        {
            "tax_id": group["tax_id"],
            "tax_amount": f"{group['amount']:.2f}",
            "taxable_amount": f"{group['taxable_base']:.2f}",
            "percent": (
                (f"{group['rate']:.2f}" if group["rate"] == group["rate"].quantize(Decimal("0.01")) else f"{group['rate']:.4f}")
                if group["kind"] == LINE_KIND_PERCENT
                else "0.00"
            ),
        }
        for group in result["tax_groups"]
    ]
    legal = {
        "line_extension_amount": f"{result['subtotal_net']:.2f}",
        "tax_exclusive_amount": f"{result['tax_exclusive_amount']:.2f}",
        "tax_inclusive_amount": f"{result['tax_inclusive_amount']:.2f}",
        "payable_amount": f"{result['payable_amount']:.2f}",
    }
    return {"lines": lines, "tax_totals": document_taxes, "legal_monetary_totals": legal}
