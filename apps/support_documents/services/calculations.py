from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any

CENT = Decimal("0.01")
ALLOWED_DS_RETENTION_IDS = {"5", "6"}  # 5=ReteIVA, 6=ReteRenta; 7=ReteICA prohibido por DSAY13


class SupportCalculationError(Exception):
    pass


def q2(value: Any) -> Decimal:
    return Decimal(str(value or "0")).quantize(CENT, rounding=ROUND_HALF_UP)


def compute_support_document_totals(lines_input: list[dict[str, Any]]) -> dict[str, Any]:
    """Calcula importes de Documento Soporte en Decimal sin restar retenciones del total fiscal."""
    if not lines_input:
        raise SupportCalculationError("Agrega al menos un concepto o línea al documento soporte.")

    computed_lines: list[dict[str, Any]] = []
    subtotal_amount = Decimal("0.00")
    discount_total = Decimal("0.00")
    tax_total = Decimal("0.00")
    retention_total = Decimal("0.00")

    for idx, raw in enumerate(lines_input, start=1):
        qty = Decimal(str(raw.get("quantity") or "1"))
        unit_price = Decimal(str(raw.get("unit_price") or "0"))
        discount = q2(raw.get("discount_amount") or "0")
        if qty <= Decimal("0"):
            raise SupportCalculationError(f"Línea {idx}: la cantidad debe ser mayor a cero.")
        if unit_price < Decimal("0"):
            raise SupportCalculationError(f"Línea {idx}: el costo unitario no puede ser negativo.")

        gross = q2(qty * unit_price)
        if discount < Decimal("0") or discount > gross:
            raise SupportCalculationError(f"Línea {idx}: el descuento no puede superar el valor bruto.")

        line_ext = q2(gross - discount)

        # Impuestos (IVA=1)
        taxes_out: list[dict[str, Any]] = []
        line_tax_sum = Decimal("0.00")
        tax_percent = Decimal(str(raw.get("tax_percent") or "0"))
        if tax_percent > Decimal("0"):
            t_amount = q2(line_ext * tax_percent / Decimal("100"))
            line_tax_sum += t_amount
            taxes_out.append(
                {
                    "tax_id": str(raw.get("tax_id") or "1"),
                    "percent": q2(tax_percent),
                    "taxable_amount": line_ext,
                    "tax_amount": t_amount,
                }
            )

        # Retenciones informativas (solo 5=ReteIVA, 6=ReteRenta; bloquea 7=ReteICA por DSAY13)
        retentions_out: list[dict[str, Any]] = []
        line_ret_sum = Decimal("0.00")
        for ret in raw.get("retentions") or []:
            r_id = str(ret.get("tax_id") or "")
            if r_id == "7":
                raise SupportCalculationError(
                    "ReteICA (tax_id=7) no está admitida en el XML del Documento Soporte (regla DIAN DSAY13)."
                )
            if r_id not in ALLOWED_DS_RETENTION_IDS:
                raise SupportCalculationError(
                    f"Retención no soportada en Documento Soporte: tax_id={r_id}. Solo ReteIVA (5) y ReteRenta (6)."
                )
            r_pct = Decimal(str(ret.get("percent") or "0"))
            if r_pct <= Decimal("0"):
                continue
            r_base = line_tax_sum if r_id == "5" else line_ext
            r_amt = q2(r_base * r_pct / Decimal("100"))
            line_ret_sum += r_amt
            retentions_out.append(
                {
                    "tax_id": r_id,
                    "percent": q2(r_pct),
                    "taxable_amount": r_base,
                    "tax_amount": r_amt,
                }
            )

        subtotal_amount += line_ext
        discount_total += discount
        tax_total += line_tax_sum
        retention_total += line_ret_sum

        computed_lines.append(
            {
                "line_order": idx,
                "product_id": raw.get("product_id") or None,
                "variant_id": raw.get("variant_id") or None,
                "code": str(raw.get("code") or f"ITEM-{idx}"),
                "description": str(raw.get("description") or "").strip(),
                "quantity": qty,
                "quantity_unit_id": str(raw.get("quantity_unit_id") or "1093"),
                "unit_name": str(raw.get("unit_name") or "UND"),
                "unit_price": unit_price,
                "discount_amount": discount,
                "line_extension_amount": line_ext,
                "operation_date": raw.get("operation_date"),
                "description_code": str(raw.get("description_code") or "1"),
                "tax_amount": line_tax_sum,
                "retention_amount": line_ret_sum,
                "taxes": taxes_out,
                "retentions": retentions_out,
            }
        )

    total_fiscal = q2(subtotal_amount + tax_total)
    net_commercial_total = q2(max(Decimal("0.00"), total_fiscal - retention_total))
    return {
        "lines": computed_lines,
        "subtotal_amount": q2(subtotal_amount),
        "discount_total": q2(discount_total),
        "tax_total": q2(tax_total),
        "retention_total": q2(retention_total),
        "total_fiscal": total_fiscal,
        "net_commercial_total": net_commercial_total,
    }
