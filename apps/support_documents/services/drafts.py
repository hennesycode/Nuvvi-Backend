from __future__ import annotations

from datetime import date
from decimal import Decimal
import uuid
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.suppliers.models import SupplierProfile
from apps.support_documents.models import (
    SupportDocument,
    SupportDocumentLine,
    SupportDocumentTax,
    SupportDocumentWithholding,
)

from .calculations import SupportCalculationError, compute_support_document_totals
from .configuration import get_or_create_ds_config


class SupportDraftError(Exception):
    def __init__(self, message: str, *, code: str = "ds_draft_error", status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _build_supplier_snapshot(supplier: SupplierProfile) -> dict[str, Any]:
    c = supplier.contact
    return {
        "supplier_id": str(supplier.id),
        "company_name": c.company_name,
        "dni": c.dni,
        "verification_digit": c.verification_digit,
        "identity_document_id": c.identity_document_id,
        "tax_residence": supplier.tax_residence,
        "invoicing_obligation": supplier.invoicing_obligation,
        "country_id": c.country_id,
        "country_name": c.country_name,
        "city_name": c.city_name,
        "address": c.address,
        "email": c.email,
    }


def save_support_document_draft(
    *,
    company,
    data: dict[str, Any],
    instance: SupportDocument | None = None,
    user=None,
) -> SupportDocument:
    """Crea o actualiza un borrador de Documento Soporte validando proveedor y cálculos Decimal."""
    supplier_id = data.get("supplier_id") or (instance.supplier_id if instance else None)
    supplier = (
        SupplierProfile.objects.select_related("contact")
        .filter(id=supplier_id, company=company, environment=company.environment, is_active=True)
        .first()
    )
    if not supplier:
        raise SupportDraftError("Selecciona un proveedor activo de la empresa.", code="supplier_not_found", status_code=404)

    if supplier.invoicing_obligation == SupplierProfile.OBLIGATION_OBLIGATED:
        raise SupportDraftError(
            "Este proveedor está clasificado como obligado a facturar. Solicita su factura electrónica de venta; "
            "no es procedente generar Documento Soporte (Concepto DIAN 20015 de 2026).",
            code="supplier_obligated_to_invoice",
            status_code=400,
        )

    if instance is not None and instance.status not in {SupportDocument.STATUS_DRAFT, SupportDocument.STATUS_REJECTED}:
        raise SupportDraftError("Solo se pueden editar borradores o documentos rechazados.", code="ds_immutable", status_code=409)

    op_date_raw = data.get("operation_date") or timezone.localdate().isoformat()
    op_date = date.fromisoformat(str(op_date_raw)[:10])
    generation_mode = str(data.get("generation_mode") or SupportDocument.MODE_INDIVIDUAL)
    desc_code = "2" if generation_mode == SupportDocument.MODE_WEEKLY else "1"

    lines_in = data.get("lines") or []
    normalized_lines = []
    for line in lines_in:
        l_copy = dict(line)
        l_copy["operation_date"] = date.fromisoformat(str(line.get("operation_date") or op_date.isoformat())[:10])
        l_copy["description_code"] = str(line.get("description_code") or desc_code)
        normalized_lines.append(l_copy)

    try:
        calc = compute_support_document_totals(normalized_lines)
    except SupportCalculationError as exc:
        raise SupportDraftError(str(exc), code="ds_calculation_error", status_code=422) from exc

    cfg = get_or_create_ds_config(company)
    operation_type_id = 10 if supplier.tax_residence == SupplierProfile.RESIDENCE_NON_RESIDENT else 9
    currency = str(data.get("currency") or "COP").upper()
    currency_id = int(data.get("currency_id") or 272)
    exchange_rate = Decimal(str(data.get("exchange_rate") or "1.000000"))

    with transaction.atomic():
        if instance is None:
            doc = SupportDocument.objects.create(
                company=company,
                environment=company.environment,
                supplier=supplier,
                supplier_snapshot=_build_supplier_snapshot(supplier),
                generation_mode=generation_mode,
                operation_type_id=operation_type_id,
                operation_date=op_date,
                due_date=date.fromisoformat(str(data["due_date"])[:10]) if data.get("due_date") else None,
                payment_method=str(data.get("payment_method") or "cash"),
                payment_means_id=int(data.get("payment_means_id") or 10),
                currency=currency,
                currency_id=currency_id,
                exchange_rate=exchange_rate,
                exchange_rate_date=op_date if currency != "COP" else None,
                subtotal_amount=calc["subtotal_amount"],
                discount_total=calc["discount_total"],
                tax_total=calc["tax_total"],
                retention_total=calc["retention_total"],
                total_fiscal=calc["total_fiscal"],
                net_commercial_total=calc["net_commercial_total"],
                resolution_number=cfg.ds_resolution_number,
                prefix=cfg.ds_prefix or "DS",
                internal_reference=f"INT-DS-{uuid.uuid4().hex[:8].upper()}",
                notes=str(data.get("notes") or ""),
                created_by=user,
            )
        else:
            doc = SupportDocument.objects.select_for_update().get(pk=instance.pk)
            doc.supplier = supplier
            doc.supplier_snapshot = _build_supplier_snapshot(supplier)
            doc.generation_mode = generation_mode
            doc.operation_type_id = operation_type_id
            doc.operation_date = op_date
            doc.due_date = date.fromisoformat(str(data["due_date"])[:10]) if data.get("due_date") else None
            doc.payment_method = str(data.get("payment_method") or "cash")
            doc.payment_means_id = int(data.get("payment_means_id") or 10)
            doc.currency = currency
            doc.currency_id = currency_id
            doc.exchange_rate = exchange_rate
            doc.subtotal_amount = calc["subtotal_amount"]
            doc.discount_total = calc["discount_total"]
            doc.tax_total = calc["tax_total"]
            doc.retention_total = calc["retention_total"]
            doc.total_fiscal = calc["total_fiscal"]
            doc.net_commercial_total = calc["net_commercial_total"]
            doc.notes = str(data.get("notes") or "")
            doc.save()
            doc.lines.all().delete()

        for ldata in calc["lines"]:
            line_obj = SupportDocumentLine.objects.create(
                document=doc,
                line_order=ldata["line_order"],
                product_id=ldata["product_id"],
                variant_id=ldata["variant_id"],
                code=ldata["code"],
                description=ldata["description"],
                quantity=ldata["quantity"],
                quantity_unit_id=ldata["quantity_unit_id"],
                unit_name=ldata["unit_name"],
                unit_price=ldata["unit_price"],
                discount_amount=ldata["discount_amount"],
                line_extension_amount=ldata["line_extension_amount"],
                operation_date=ldata["operation_date"],
                description_code=ldata["description_code"],
                tax_amount=ldata["tax_amount"],
                retention_amount=ldata["retention_amount"],
            )
            for t in ldata["taxes"]:
                SupportDocumentTax.objects.create(
                    document=doc,
                    line=line_obj,
                    tax_id=t["tax_id"],
                    percent=t["percent"],
                    taxable_amount=t["taxable_amount"],
                    tax_amount=t["tax_amount"],
                )
            for r in ldata["retentions"]:
                SupportDocumentWithholding.objects.create(
                    document=doc,
                    line=line_obj,
                    tax_id=r["tax_id"],
                    percent=r["percent"],
                    taxable_amount=r["taxable_amount"],
                    tax_amount=r["tax_amount"],
                )
    return doc


def clone_support_document(doc: SupportDocument, *, user=None) -> SupportDocument:
    """Clona un Documento Soporte a un borrador nuevo sin copiar CUDS, consecutivo ni UUID."""
    lines = []
    for line in doc.lines.prefetch_related("taxes", "withholdings").all():
        tax_pct = Decimal("0")
        first_tax = line.taxes.first()
        if first_tax:
            tax_pct = first_tax.percent
        lines.append(
            {
                "product_id": line.product_id,
                "variant_id": line.variant_id,
                "code": line.code,
                "description": line.description,
                "quantity": str(line.quantity),
                "quantity_unit_id": line.quantity_unit_id,
                "unit_name": line.unit_name,
                "unit_price": str(line.unit_price),
                "discount_amount": str(line.discount_amount),
                "tax_percent": str(tax_pct),
                "retentions": [{"tax_id": r.tax_id, "percent": str(r.percent)} for r in line.withholdings.all()],
            }
        )
    return save_support_document_draft(
        company=doc.company,
        data={
            "supplier_id": str(doc.supplier_id),
            "generation_mode": doc.generation_mode,
            "operation_date": timezone.localdate().isoformat(),
            "payment_method": doc.payment_method,
            "payment_means_id": doc.payment_means_id,
            "currency": doc.currency,
            "currency_id": doc.currency_id,
            "exchange_rate": str(doc.exchange_rate),
            "notes": doc.notes,
            "lines": lines,
        },
        user=user,
    )


def delete_support_document_draft(doc: SupportDocument) -> None:
    if doc.status != SupportDocument.STATUS_DRAFT:
        raise SupportDraftError(
            "Solo se pueden eliminar borradores que nunca han sido transmitidos.",
            code="cannot_delete_transmitted",
            status_code=400,
        )
    doc.delete()
