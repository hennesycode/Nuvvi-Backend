from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any

from apps.suppliers.models import SupplierProfile
from apps.support_documents.models import SupportAdjustmentNote, SupportDocument


def _clean_ds_mobile(raw_mobile: Any) -> str:
    digits = "".join(ch for ch in str(raw_mobile or "") if ch.isdigit())
    if digits.startswith("57") and len(digits) == 12:
        digits = digits[2:]
    return digits if 7 <= len(digits) <= 15 else ""


def _parse_int_or_default(value: Any, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def build_ds_customer_payload(supplier: SupplierProfile) -> dict[str, Any]:
    """Construye el bloque customer de MATIAS diferenciando residente vs no residente (DSAJ17b)."""
    c = supplier.contact
    if supplier.tax_residence == SupplierProfile.RESIDENCE_NON_RESIDENT:
        return {
            "country_id": str(c.country_id),
            "identity_document_id": str(c.identity_document_id or "10"),
            "company_name": c.company_name,
            "dni": str(c.dni),
            "address": c.address,
            "city_name": c.city_name,
            "postal_code": str(c.postal_code or "000000"),
            "email": c.email,
        }

    payload: dict[str, Any] = {
        "country_id": str(c.country_id or "45"),
        "identity_document_id": str(c.identity_document_id or "3"),
        "type_organization_id": _parse_int_or_default(c.type_organization_id, 2),
        "tax_regime_id": _parse_int_or_default(c.tax_regime_id, 2),
        "tax_level_id": _parse_int_or_default(c.tax_level_id, 5),
        "company_name": c.company_name,
        "dni": str(c.dni),
        "email": c.email,
        "address": c.address or "Sin dirección",
        "postal_code": str(c.postal_code or "000000"),
    }
    clean_mobile = _clean_ds_mobile(c.mobile)
    if clean_mobile:
        payload["mobile"] = clean_mobile
    if c.city_id:
        payload["city_id"] = str(c.city_id)
    return payload


def build_support_document_payload(
    doc: SupportDocument,
    *,
    resolution_number: str = "",
    idempotency_key: str = "",
) -> dict[str, Any]:
    """Payload oficial MATIAS UBL 2.1 para POST /auto-increment/support-documents (sin document_number)."""
    tax_groups: dict[tuple[str, str], dict[str, Decimal]] = defaultdict(
        lambda: {"tax_amount": Decimal("0.00"), "taxable_amount": Decimal("0.00")}
    )
    ret_groups: dict[tuple[str, str], dict[str, Decimal]] = defaultdict(
        lambda: {"tax_amount": Decimal("0.00"), "taxable_amount": Decimal("0.00")}
    )

    lines_payload: list[dict[str, Any]] = []
    taxable_total = Decimal("0.00")

    for line in doc.lines.prefetch_related("taxes", "withholdings").all():
        line_taxes = []
        for t in line.taxes.all():
            key = (str(t.tax_id), f"{t.percent:.2f}")
            tax_groups[key]["tax_amount"] += t.tax_amount
            tax_groups[key]["taxable_amount"] += t.taxable_amount
            line_taxes.append(
                {
                    "tax_id": str(t.tax_id),
                    "tax_amount": float(t.tax_amount),
                    "taxable_amount": float(t.taxable_amount),
                    "percent": float(t.percent),
                }
            )
        if line_taxes:
            # FAU02: cada línea con impuestos cuenta su base gravable una sola vez.
            taxable_total += line.line_extension_amount

        line_rets = []
        for r in line.withholdings.all():
            if str(r.tax_id) not in {"5", "6"}:
                continue
            rkey = (str(r.tax_id), f"{r.percent:.2f}")
            ret_groups[rkey]["tax_amount"] += r.tax_amount
            ret_groups[rkey]["taxable_amount"] += r.taxable_amount
            line_rets.append(
                {
                    "tax_id": str(r.tax_id),
                    "tax_amount": float(r.tax_amount),
                    "taxable_amount": float(r.taxable_amount),
                    "percent": float(r.percent),
                }
            )

        line_obj: dict[str, Any] = {
            "invoiced_quantity": f"{line.quantity:.2f}",
            "quantity_units_id": str(line.quantity_unit_id or "1093"),
            "um": str(line.unit_name or "UND"),
            "line_extension_amount": f"{line.line_extension_amount:.2f}",
            "free_of_charge_indicator": False,
            "description": line.description,
            "code": line.code or "DS-ITEM",
            "type_item_identifications_id": "4",
            "reference_price_id": "1",
            "price_amount": f"{line.unit_price:.2f}",
            "base_quantity": f"{line.quantity:.2f}",
            "invoice_period": {
                "start_date": line.operation_date.isoformat(),
                "description_code": _parse_int_or_default(line.description_code, 1),
            },
        }
        if line_taxes:
            line_obj["tax_totals"] = line_taxes
        if line_rets:
            line_obj["tax_retentions"] = line_rets
        lines_payload.append(line_obj)

    payload: dict[str, Any] = {
        "uuid": str(idempotency_key or doc.document_uuid),
        "operation_type_id": int(doc.operation_type_id),
        "type_document_id": 11,
        "graphic_representation": 0,
        "send_email": 0,
        "currency_id": 272,  # Siempre COP en raíz (regla DIAN FAD15a); divisa destino va en payment_exchange_rate
        "notes": doc.notes or "",
        "payments": [
            {
                "payment_method_id": 1 if doc.payment_method == "cash" else 2,
                "means_payment_id": int(doc.payment_means_id or 10),
                "value_paid": f"{doc.total_fiscal:.2f}",
            }
        ],
        "customer": build_ds_customer_payload(doc.supplier),
        "lines": lines_payload,
        "legal_monetary_totals": {
            "line_extension_amount": f"{doc.subtotal_amount:.2f}",
            "tax_exclusive_amount": f"{taxable_total:.2f}",
            "tax_inclusive_amount": f"{doc.total_fiscal:.2f}",
            "payable_amount": f"{doc.total_fiscal:.2f}",
        },
    }
    if resolution_number or doc.resolution_number:
        payload["resolution_number"] = resolution_number or doc.resolution_number
    if doc.prefix:
        payload["prefix"] = doc.prefix
    if tax_groups:
        payload["tax_totals"] = [
            {
                "tax_id": k[0],
                "percent": float(k[1]),
                "tax_amount": float(v["tax_amount"]),
                "taxable_amount": float(v["taxable_amount"]),
            }
            for k, v in tax_groups.items()
        ]
    if ret_groups:
        payload["tax_retentions"] = [
            {
                "tax_id": k[0],
                "percent": float(k[1]),
                "tax_amount": float(v["tax_amount"]),
                "taxable_amount": float(v["taxable_amount"]),
            }
            for k, v in ret_groups.items()
        ]
    _attach_exchange_rate(payload, doc)
    return payload


def _attach_exchange_rate(payload: dict[str, Any], doc: SupportDocument) -> None:
    """Agrega payment_exchange_rate (FAR03) sin alterar currency_id=272 en raíz (FAD15a)."""
    if doc.currency != "COP" and doc.exchange_rate > Decimal("0") and doc.exchange_rate != Decimal("1"):
        rate = float(doc.exchange_rate)
        payload["payment_exchange_rate"] = {
            "currency_id": int(doc.currency_id),
            "exchange_rate": rate,
            "base_rate": rate,
            "rate_date": (doc.exchange_rate_date or doc.operation_date).isoformat(),
        }


def build_adjustment_note_payload(
    note: SupportAdjustmentNote,
    *,
    resolution_number: str = "",
    idempotency_key: str = "",
) -> dict[str, Any]:
    """Payload oficial MATIAS UBL 2.1 para POST /auto-increment/adjustment-notes (type_document_id=15)."""
    src = note.source_document
    src_date = (src.issue_date.date() if src.issue_date else src.operation_date).isoformat()
    tax_groups: dict[str, dict[str, Decimal]] = defaultdict(
        lambda: {"tax_amount": Decimal("0.00"), "taxable_amount": Decimal("0.00")}
    )
    taxable_total = Decimal("0.00")
    lines_payload = []
    for line in note.lines.all():
        line_item: dict[str, Any] = {
            "invoiced_quantity": f"{line.quantity:.2f}",
            "quantity_units_id": "1093",
            "line_extension_amount": f"{line.line_extension_amount:.2f}",
            "free_of_charge_indicator": False,
            "description": line.description,
            "code": line.code or "NA-ITEM",
            "type_item_identifications_id": "4",
            "reference_price_id": "1",
            "price_amount": f"{line.unit_price:.2f}",
            "base_quantity": f"{line.quantity:.2f}",
            "invoice_period": {
                "start_date": line.operation_date.isoformat(),
                "description_code": 1,
            },
        }
        line_tax_amt = Decimal(str(getattr(line, "tax_amount", 0) or 0))
        if hasattr(line, "tax_percent") and getattr(line, "tax_percent") is not None:
            line_tax_pct = Decimal(str(getattr(line, "tax_percent") or 0))
        elif line_tax_amt > Decimal("0.00") and line.line_extension_amount > Decimal("0.00"):
            line_tax_pct = (line_tax_amt * Decimal("100") / line.line_extension_amount).quantize(Decimal("0.01"))
        else:
            line_tax_pct = Decimal("0.00")
        if line_tax_amt > Decimal("0.00") or line_tax_pct > Decimal("0.00"):
            pct_key = f"{line_tax_pct:.2f}"
            tax_groups[pct_key]["tax_amount"] += line_tax_amt
            tax_groups[pct_key]["taxable_amount"] += line.line_extension_amount
            taxable_total += line.line_extension_amount
            line_item["tax_totals"] = [
                {
                    "tax_id": "1",
                    "tax_amount": f"{line_tax_amt:.2f}",
                    "taxable_amount": f"{line.line_extension_amount:.2f}",
                    "percent": pct_key,
                }
            ]
        lines_payload.append(line_item)

    src_fiscal_number = str(src.fiscal_number or "").strip()
    if not src_fiscal_number:
        raise ValueError("El Documento Soporte origen no tiene folio fiscal auténtico asignado.")
    payload: dict[str, Any] = {
        "uuid": str(idempotency_key or note.document_uuid),
        "operation_type_id": int(note.operation_type_id),
        "type_document_id": 15,
        "graphic_representation": 0,
        "send_email": 0,
        "currency_id": 272,
        "notes": note.notes or note.discrepancy_description,
        "discrepancy_response": {
            "reference_id": src_fiscal_number,
            "response_id": str(note.discrepancy_response_id or "11"),
            "description": note.discrepancy_description,
        },
        "billing_reference": {
            "number": src_fiscal_number,
            "date": src_date,
            "uuid": src.cuds,
            "scheme_name": "CUDS-SHA384",
        },
        "payments": [
            {
                "payment_method_id": 1 if src.payment_method == "cash" else 2,
                "means_payment_id": int(src.payment_means_id or 10),
                "value_paid": f"{note.total_fiscal:.2f}",
            }
        ],
        "customer": build_ds_customer_payload(src.supplier),
        "lines": lines_payload,
        "legal_monetary_totals": {
            "line_extension_amount": f"{note.subtotal_amount:.2f}",
            "tax_exclusive_amount": f"{taxable_total:.2f}",
            "tax_inclusive_amount": f"{note.total_fiscal:.2f}",
            "payable_amount": f"{note.total_fiscal:.2f}",
        },
    }
    if tax_groups:
        payload["tax_totals"] = [
            {
                "tax_id": "1",
                "tax_amount": f"{v['tax_amount']:.2f}",
                "taxable_amount": f"{v['taxable_amount']:.2f}",
                "percent": k,
            }
            for k, v in tax_groups.items()
        ]
    if resolution_number:
        payload["resolution_number"] = resolution_number
    if note.prefix:
        payload["prefix"] = note.prefix
    _attach_exchange_rate(payload, src)
    return payload
