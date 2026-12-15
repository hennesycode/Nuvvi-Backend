from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from django.db import transaction

from apps.radian.services.deadlines import is_colombian_business_day
from apps.suppliers.models import SupplierProfile
from apps.support_documents.models import SupportDocument, SupportDocumentOperation

from .calculations import q2
from .drafts import SupportDraftError, save_support_document_draft


def last_colombian_business_day_of_week(op_date: date) -> date:
    """Calcula el último día hábil colombiano de la semana fiscal (no asume siempre viernes)."""
    sunday = op_date + timedelta(days=(6 - op_date.weekday()))
    cursor = sunday
    while cursor >= op_date:
        if is_colombian_business_day(cursor):
            return cursor
        cursor -= timedelta(days=1)
    return op_date


def fiscal_week_key(op_date: date) -> str:
    iso = op_date.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def register_weekly_operation(*, company, data: dict[str, Any]) -> SupportDocumentOperation:
    supplier_id = data.get("supplier_id")
    supplier = (
        SupplierProfile.objects.filter(
            id=supplier_id, company=company, environment=company.environment, is_active=True
        )
        .select_related("contact")
        .first()
    )
    if not supplier:
        raise SupportDraftError("Proveedor no encontrado.", code="supplier_not_found", status_code=404)
    if supplier.invoicing_obligation == SupplierProfile.OBLIGATION_OBLIGATED:
        raise SupportDraftError(
            "El proveedor está obligado a facturar; no aplica acumulación para Documento Soporte.",
            code="supplier_obligated_to_invoice",
            status_code=400,
        )

    op_date = date.fromisoformat(str(data["operation_date"])[:10])
    qty = Decimal(str(data.get("quantity") or "1"))
    unit_price = Decimal(str(data.get("unit_price") or "0"))
    tax_pct = Decimal(str(data.get("tax_percent") or "0"))
    subtotal = q2(qty * unit_price)
    tax_amt = q2(subtotal * tax_pct / Decimal("100"))
    total_amt = q2(subtotal + tax_amt)

    return SupportDocumentOperation.objects.create(
        company=company,
        environment=company.environment,
        supplier=supplier,
        operation_date=op_date,
        fiscal_week=fiscal_week_key(op_date),
        deadline_date=last_colombian_business_day_of_week(op_date),
        currency=str(data.get("currency") or "COP").upper(),
        description=str(data["description"]).strip(),
        code=str(data.get("code") or ""),
        quantity=qty,
        unit_price=unit_price,
        subtotal_amount=subtotal,
        tax_percent=tax_pct,
        tax_amount=tax_amt,
        total_amount=total_amt,
    )


def group_operations_into_support_document(
    *,
    company,
    supplier_id,
    fiscal_week: str,
    operation_ids: list[str] | None = None,
    user=None,
) -> SupportDocument:
    """Agrupa operaciones compatibles de la misma empresa, proveedor, semana y moneda."""
    with transaction.atomic():
        qs = SupportDocumentOperation.objects.select_for_update().filter(
            company=company,
            environment=company.environment,
            supplier_id=supplier_id,
            fiscal_week=fiscal_week,
            status="pending",
            support_document__isnull=True,
        )
        if operation_ids:
            qs = qs.filter(id__in=operation_ids)
        ops = list(qs.order_by("operation_date", "created_at"))
        if not ops:
            raise SupportDraftError(
                "No hay operaciones pendientes compatibles para acumular en esa semana.",
                code="no_pending_operations",
                status_code=400,
            )

        currencies = {op.currency for op in ops}
        if len(currencies) > 1:
            raise SupportDraftError(
                "No se pueden mezclar operaciones de distintas monedas en un mismo Documento Soporte.",
                code="currency_mismatch",
                status_code=400,
            )

        lines = [
            {
                "code": op.code or "OP-SEM",
                "description": op.description,
                "quantity": str(op.quantity),
                "unit_price": str(op.unit_price),
                "tax_percent": str(op.tax_percent),
                "operation_date": op.operation_date.isoformat(),
                "description_code": "2",
            }
            for op in ops
        ]
        doc = save_support_document_draft(
            company=company,
            data={
                "supplier_id": str(supplier_id),
                "generation_mode": SupportDocument.MODE_WEEKLY,
                "operation_date": ops[-1].operation_date.isoformat(),
                "currency": ops[0].currency,
                "notes": f"Acumulado semanal {fiscal_week} ({len(ops)} operaciones).",
                "lines": lines,
            },
            user=user,
        )
        SupportDocumentOperation.objects.filter(id__in=[op.id for op in ops]).update(
            status="grouped",
            support_document=doc,
        )
        return doc
