"""Servicios de dominio, saldos parciales, payload MATIAS y catálogos para Notas Crédito/Débito."""
from __future__ import annotations

from decimal import Decimal
from urllib.parse import urlencode
import uuid

from django.db import transaction
from django.utils import timezone

from apps.dian.matias_service import decrypt_secret, matias_request
from apps.inventory.models import StorageLocation

from .emission import _connection
from .fiscal import _build_customer
from .models import (
    ElectronicNote,
    ElectronicNoteLine,
    ElectronicNoteLineTax,
    SalesInvoice,
)
from .money import compute_document
from .serializers import build_stored_matias_money

CREDIT_CORRECTION_FALLBACK = [
    {"id": "1", "code": "1", "name": "Devolución parcial de los bienes y/o no aceptación parcial del servicio"},
    {"id": "2", "code": "2", "name": "Anulación de factura electrónica"},
    {"id": "3", "code": "3", "name": "Rebaja o descuento parcial o total"},
    {"id": "4", "code": "4", "name": "Ajuste de precio"},
    {"id": "5", "code": "5", "name": "Otros"},
]

DEBIT_CORRECTION_FALLBACK = [
    {"id": "1", "code": "1", "name": "Intereses"},
    {"id": "2", "code": "2", "name": "Gastos por cobrar"},
    {"id": "3", "code": "3", "name": "Cambio del valor"},
    {"id": "4", "code": "4", "name": "Otros"},
]

OPERATION_TYPES_FALLBACK = [
    {"id": 12, "code": "20", "name": "Nota Crédito que referencia una factura electrónica"},
    {"id": 14, "code": "30", "name": "Nota Débito que referencia una factura electrónica"},
]

IN_FLIGHT_NOTE_STATUSES = (
    ElectronicNote.STATUS_PREPARED,
    ElectronicNote.STATUS_SENDING,
    ElectronicNote.STATUS_PENDING,
    ElectronicNote.STATUS_UNCERTAIN,
)


class NoteError(Exception):
    def __init__(self, message, code="note_error", status_code=400, details=None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.details = details or {}


def company_is_iva_responsible(company) -> bool | None:
    """Determina si el emisor es responsable de IVA según sus campos fiscales reales.

    Retorna:
    - ``False`` si está marcado como no responsable de IVA (código 49 / texto 'no responsable').
    - ``True`` si está marcado como responsable de IVA (código 48 / 'impuesto sobre las ventas - iva').
    - ``None`` si los campos fiscales no permiten determinarlo de forma concluyente.
    """
    code = str(getattr(company, "accounting_regime_code", "") or "").strip()
    acc_name = str(getattr(company, "accounting_regime_name", "") or "").strip().lower()
    fiscal_code = str(getattr(company, "fiscal_regime_code", "") or "").strip().upper()
    fiscal_name = str(getattr(company, "fiscal_regime_name", "") or "").strip().lower()

    if code == "49" or "no responsable" in acc_name or "no_responsable" in fiscal_name or "no responsable" in fiscal_name:
        return False
    if code == "48" or fiscal_code in {"48", "O-48"} or (
        ("iva" in acc_name and "no responsable" not in acc_name)
        or ("responsable de iva" in fiscal_name and "no responsable" not in fiscal_name)
    ):
        return True
    return None


def _is_positive_iva_tax(tax: dict) -> bool:
    if not isinstance(tax, dict):
        return False
    code = str(tax.get("code") or "").strip()
    tax_id = str(tax.get("tax_id") or "").strip()
    name = str(tax.get("name") or "").strip().lower()
    is_iva = code == "01" or tax_id == "1" or "iva" in name
    if not is_iva:
        return False
    try:
        rate = Decimal(str(tax.get("rate") or 0))
    except Exception:
        rate = Decimal("0")
    try:
        fixed = Decimal(str(tax.get("fixed_amount") or 0))
    except Exception:
        fixed = Decimal("0")
    return rate > Decimal("0") or fixed > Decimal("0")


def _dedupe_note_reasons(rows: list[dict], *, fallback_map: dict[str, str] | None = None) -> list[dict]:
    seen: set[tuple[str, str]] = set()
    unique: list[dict] = []
    for row in rows:
        code = str(row.get("code") or "").strip()
        name = str(row.get("name") or "").strip()
        if not name and fallback_map and code in fallback_map:
            name = fallback_map[code]
        if not code and not name:
            continue
        if not name:
            continue
        key = (code, name.lower())
        if key in seen:
            continue
        seen.add(key)
        unique.append({"id": str(row.get("id") or code), "code": code, "name": name})
    return unique


def _extract_reason_name(raw: dict, fallback_map: dict[str, str]) -> str:
    for key in ("name", "description", "concept", "label", "title"):
        val = str(raw.get(key) or "").strip()
        if val:
            return val
    code = str(raw.get("code") or raw.get("id") or "").strip()
    return fallback_map.get(code, "")


_VALID_FEV_CREDIT_CODES = {"1", "2", "3", "4", "5"}
_VALID_FEV_DEBIT_CODES = {"1", "2", "3", "4"}
_FEV_CREDIT_FORBIDDEN_TERMS = (
    "interes",
    "interés",
    "gastos por cobrar",
    "cambio del valor",
    "documento soporte",
    "no obligado",
    "pos",
    "equivalente",
    "proveedor",
)
_FEV_DEBIT_FORBIDDEN_TERMS = (
    "devolucion",
    "devolución",
    "anulacion",
    "anulación",
    "rebaja",
    "descuento",
    "documento soporte",
    "no obligado",
    "pos",
    "equivalente",
    "proveedor",
)


def _extract_reason_doc_type(raw: dict) -> str:
    for key in ("type_document_id", "document_type_id", "document_type", "type"):
        val = raw.get(key)
        if val is not None and str(val).strip() != "":
            return str(val).strip().lower()
    return ""


def _is_valid_fev_credit_reason(raw: dict, name: str) -> bool:
    doc_type = _extract_reason_doc_type(raw)
    if doc_type not in ("5", "91", "credit", "credit_note"):
        return False
    code = str(raw.get("code") or raw.get("id") or "").strip()
    if code not in _VALID_FEV_CREDIT_CODES:
        return False
    low = name.lower()
    return not any(term in low for term in _FEV_CREDIT_FORBIDDEN_TERMS)


def _is_valid_fev_debit_reason(raw: dict, name: str) -> bool:
    doc_type = _extract_reason_doc_type(raw)
    if doc_type not in ("4", "92", "debit", "debit_note"):
        return False
    code = str(raw.get("code") or raw.get("id") or "").strip()
    if code not in _VALID_FEV_DEBIT_CODES:
        return False
    low = name.lower()
    return not any(term in low for term in _FEV_DEBIT_FORBIDDEN_TERMS)


def get_note_catalogs(company) -> dict:
    """Consulta catálogos oficiales (/correction-notes y /operation-type) con respaldo DIAN estricto."""
    credit_fallback_map = {r["code"]: r["name"] for r in CREDIT_CORRECTION_FALLBACK}
    debit_fallback_map = {r["code"]: r["name"] for r in DEBIT_CORRECTION_FALLBACK}
    credit_reasons = list(CREDIT_CORRECTION_FALLBACK)
    debit_reasons = list(DEBIT_CORRECTION_FALLBACK)
    operation_types = list(OPERATION_TYPES_FALLBACK)

    try:
        connection, link = _connection(company)
        if connection and connection.enabled:
            token = decrypt_secret(connection.encrypted_access_token)
            client_uuid = (link.matias_client_uuid if link else "") or ""
            query = urlencode({"client_uuid": client_uuid}) if client_uuid else ""
            corr_ep = f"/correction-notes?{query}" if query else "/correction-notes"
            corr = matias_request(connection, corr_ep, method="GET", token=token, timeout=10)
            if corr.get("ok") and isinstance(corr.get("data"), dict):
                raw_corr = corr["data"]
                data_records = raw_corr.get("dataRecords") if isinstance(raw_corr.get("dataRecords"), dict) else {}
                rows = (
                    data_records.get("data")
                    or raw_corr.get("data")
                    or raw_corr.get("correction_notes")
                    or []
                )
                if isinstance(rows, list) and rows:
                    parsed_credit = []
                    parsed_debit = []
                    for r in rows:
                        if not isinstance(r, dict):
                            continue
                        code = str(r.get("code") or r.get("id") or "").strip()
                        c_name = _extract_reason_name(r, credit_fallback_map)
                        d_name = _extract_reason_name(r, debit_fallback_map)
                        if _is_valid_fev_credit_reason(r, c_name):
                            parsed_credit.append({"id": str(r.get("id") or code), "code": code, "name": c_name})
                        if _is_valid_fev_debit_reason(r, d_name):
                            parsed_debit.append({"id": str(r.get("id") or code), "code": code, "name": d_name})
                    deduped_credit = _dedupe_note_reasons(parsed_credit, fallback_map=credit_fallback_map)
                    deduped_debit = _dedupe_note_reasons(parsed_debit, fallback_map=debit_fallback_map)
                    if deduped_credit:
                        credit_reasons = deduped_credit
                    if deduped_debit:
                        debit_reasons = deduped_debit
    except Exception:  # noqa: BLE001 - el fallback DIAN oficial mantiene operativa la UI
        pass

    return {
        "credit_reasons": _dedupe_note_reasons(credit_reasons, fallback_map=credit_fallback_map),
        "debit_reasons": _dedupe_note_reasons(debit_reasons, fallback_map=debit_fallback_map),
        "operation_types": operation_types,
    }


def invoice_adjustment_summary(invoice: SalesInvoice) -> dict:
    """Calcula saldos disponibles por línea y totales comerciales acumulados sin alterar la factura original."""
    notes = list(
        invoice.electronic_notes.prefetch_related("lines")
        .filter(status__in=(ElectronicNote.STATUS_VALIDATED, *IN_FLIGHT_NOTE_STATUSES))
        .order_by("created_at")
    )
    validated_credit = Decimal("0.00")
    inflight_credit = Decimal("0.00")
    validated_debit = Decimal("0.00")
    inflight_debit = Decimal("0.00")
    has_full_cancellation = False

    returned_qty_by_line: dict[str, Decimal] = {}
    credited_amount_by_line: dict[str, Decimal] = {}

    for note in notes:
        total = Decimal(str(note.total or 0))
        is_validated = note.status == ElectronicNote.STATUS_VALIDATED
        if note.note_type == ElectronicNote.TYPE_CREDIT:
            if is_validated:
                validated_credit += total
            else:
                inflight_credit += total
            if note.adjustment_kind == ElectronicNote.ADJUSTMENT_FULL_CANCELLATION:
                has_full_cancellation = True
            for line in note.lines.all():
                if not line.source_line_id:
                    continue
                lid = str(line.source_line_id)
                credited_amount_by_line[lid] = credited_amount_by_line.get(lid, Decimal("0.00")) + Decimal(str(line.total or 0))
                if note.physical_return or note.adjustment_kind in (
                    ElectronicNote.ADJUSTMENT_RETURN,
                    ElectronicNote.ADJUSTMENT_FULL_CANCELLATION,
                ):
                    returned_qty_by_line[lid] = returned_qty_by_line.get(lid, Decimal("0.000")) + Decimal(str(line.quantity or 0))
        else:
            if is_validated:
                validated_debit += total
            else:
                inflight_debit += total

    original_total = Decimal(str(invoice.total or 0))
    commercial_adjusted_total = max(original_total + validated_debit - validated_credit, Decimal("0.00"))
    available_credit_amount = max(original_total + validated_debit - validated_credit - inflight_credit, Decimal("0.00"))

    if has_full_cancellation or (validated_credit > Decimal("0.00") and commercial_adjusted_total <= Decimal("0.01")):
        commercial_status = "cancelled"
        commercial_status_label = "Anulada mediante nota crédito"
    elif validated_credit > Decimal("0.00"):
        commercial_status = "partially_adjusted"
        commercial_status_label = "Ajustada parcialmente"
    elif validated_debit > Decimal("0.00"):
        commercial_status = "with_debit_charges"
        commercial_status_label = "Con cargos adicionales"
    else:
        commercial_status = "unadjusted"
        commercial_status_label = "Sin ajustes"

    line_balances = []
    for line in invoice.lines.prefetch_related("taxes").order_by("position", "id"):
        lid = str(line.id)
        orig_qty = Decimal(str(line.quantity or 0))
        orig_line_total = Decimal(str(line.total or 0))
        used_qty = returned_qty_by_line.get(lid, Decimal("0.000"))
        used_amt = credited_amount_by_line.get(lid, Decimal("0.00"))
        avail_qty = max(orig_qty - used_qty, Decimal("0.000"))
        avail_amt = max(orig_line_total - used_amt, Decimal("0.00"))
        line_balances.append(
            {
                "line_id": lid,
                "variant_id": str(line.variant_id) if line.variant_id else None,
                "product_id": str(line.product_id) if line.product_id else None,
                "product_name": line.product_name,
                "variant_sku": line.variant_sku,
                "description": line.description,
                "unit_id": line.unit_code or "70",
                "unit_code": line.unit_code,
                "unit_name": line.unit_name,
                "original_quantity": f"{orig_qty:.3f}",
                "credited_quantity": f"{used_qty:.3f}",
                "available_quantity": f"{avail_qty:.3f}",
                "unit_price": f"{Decimal(str(line.unit_price or 0)):.4f}",
                "net_unit_price": f"{Decimal(str(line.net_unit_price or 0)):.4f}",
                "price_includes_tax": bool(line.price_includes_tax),
                "discount_type": "percent" if Decimal(str(line.discount_percent or 0)) > 0 else "",
                "discount_value": f"{Decimal(str(line.discount_percent or 0)):.4f}",
                "original_total": f"{orig_line_total:.2f}",
                "credited_amount": f"{used_amt:.2f}",
                "available_amount": f"{avail_amt:.2f}",
                "taxes": [
                    {
                        "tax_id": t.tax_id,
                        "code": t.code,
                        "name": t.name,
                        "kind": t.kind,
                        "rate": str(t.rate),
                    }
                    for t in line.taxes.all()
                ],
            }
        )

    return {
        "invoice_id": str(invoice.id),
        "fiscal_number": invoice.fiscal_number or invoice.display_number,
        "warehouse_id": str(invoice.warehouse_id) if invoice.warehouse_id else None,
        "location_id": str(invoice.location_id) if invoice.location_id else None,
        "original_total": f"{original_total:.2f}",
        "validated_credit_total": f"{validated_credit:.2f}",
        "inflight_credit_total": f"{inflight_credit:.2f}",
        "validated_debit_total": f"{validated_debit:.2f}",
        "inflight_debit_total": f"{inflight_debit:.2f}",
        "available_credit_amount": f"{available_credit_amount:.2f}",
        "commercial_adjusted_total": f"{commercial_adjusted_total:.2f}",
        "commercial_status": commercial_status,
        "commercial_status_label": commercial_status_label,
        "has_prior_notes": bool(notes),
        "can_full_cancel": not bool(notes) and invoice.status == SalesInvoice.STATUS_VALIDATED,
        "lines": line_balances,
    }


def _compute_note_money(lines_data: list[dict]) -> dict:
    return compute_document(
        [
            {
                "quantity": item.get("quantity"),
                "unit_price": item.get("unit_price"),
                "price_includes_tax": bool(item.get("price_includes_tax", False)),
                "discount_type": item.get("discount_type") or "",
                "discount_value": item.get("discount_value") or "0",
                "taxes": item.get("taxes") or [],
            }
            for item in lines_data
        ]
    )


def assert_invoice_allows_electronic_note(
    invoice: SalesInvoice,
    *,
    note_type: str = "",
    adjustment_kind: str = "",
    refresh_remote: bool = False,
) -> None:
    """Bloquea notas crédito/débito asociadas por CUFE a facturas aceptadas en RADIAN (033/034).

    Fundamento: Decreto 1074 de 2015 art. 2.2.2.53.4 par. 3, Conceptos DIAN 4716/2023,
    8632/2025 y 11867/2025. No altera notas históricas ya validadas.
    """
    from django.db.models import Q
    from apps.radian.models import RadianDocument, RadianEvent

    cufe = str(invoice.cufe or "").strip().lower()
    if refresh_remote and cufe:
        try:
            from apps.radian.services.matias_client import call_matias_radian
            from apps.radian.services.synchronization import MATIAS_EVENT_TYPE_TO_CODE

            res = call_matias_radian(invoice.company, f"/events/status/{cufe}", method="GET", timeout=10)
            resp_dian = (res.get("data") or {}).get("ResponseDian") or {}
            events_raw = resp_dian.get("events") if isinstance(resp_dian, dict) else None
            if isinstance(events_raw, list):
                doc = RadianDocument.objects.filter(
                    company=invoice.company,
                    environment=invoice.environment,
                    cufe_cude=cufe,
                ).first()
                for ev in events_raw:
                    if not isinstance(ev, dict):
                        continue
                    code = MATIAS_EVENT_TYPE_TO_CODE.get(ev.get("code") or ev.get("type_event_id"))
                    st = str(ev.get("document_status") or "").upper()
                    if doc and code in {RadianEvent.CODE_033, RadianEvent.CODE_034} and st == RadianEvent.STATUS_ACCEPTED:
                        RadianEvent.objects.update_or_create(
                            document=doc,
                            event_code=code,
                            defaults={
                                "company": invoice.company,
                                "environment": invoice.environment,
                                "status": RadianEvent.STATUS_ACCEPTED,
                            },
                        )
        except Exception:
            # Si MATIAS no responde en consulta previa, prevalece la verificación local sin inventar estados.
            pass

    accepted_filter = Q(document__sales_invoice=invoice)
    if cufe:
        accepted_filter |= Q(
            document__company=invoice.company,
            document__environment=invoice.environment,
            document__cufe_cude=cufe,
        )

    accepted_event = (
        RadianEvent.objects.filter(
            accepted_filter,
            event_code__in=[RadianEvent.CODE_033, RadianEvent.CODE_034],
            status=RadianEvent.STATUS_ACCEPTED,
        )
        .values_list("event_code", flat=True)
        .first()
    )
    if accepted_event:
        raise NoteError(
            f"La factura {invoice.fiscal_number or cufe[:12]} cuenta con evento RADIAN {accepted_event} "
            "aceptado como título valor irrevocable (Decreto 1074 de 2015 art. 2.2.2.53.4 par. 3; "
            "Conceptos DIAN 8632 y 11867 de 2025). No es procedente emitir notas crédito "
            "(anulación, devolución o ajuste) ni notas débito asociadas a su CUFE.",
            code="radian_accepted_note_blocked",
            status_code=409,
        )


def save_note_draft(*, company, invoice: SalesInvoice, data: dict, instance: ElectronicNote | None = None, actor=None) -> ElectronicNote:
    """Crea o actualiza un borrador de Nota Crédito o Débito validando saldos e historial de la factura."""
    if invoice.company_id != company.id or invoice.environment != company.environment:
        raise NoteError("La factura seleccionada no pertenece a la empresa o ambiente activo.", code="invoice_scope_mismatch", status_code=403)
    if invoice.status != SalesInvoice.STATUS_VALIDATED or not invoice.cufe:
        raise NoteError(
            "Solo se pueden emitir notas sobre facturas electrónicas validadas con CUFE.",
            code="invoice_not_validated",
            status_code=400,
        )

    note_type = data.get("note_type") or (instance.note_type if instance else ElectronicNote.TYPE_CREDIT)
    if note_type not in (ElectronicNote.TYPE_CREDIT, ElectronicNote.TYPE_DEBIT):
        raise NoteError("Tipo de nota inválido.", code="invalid_note_type", status_code=400)

    adjustment_kind = data.get("adjustment_kind") or (
        ElectronicNote.ADJUSTMENT_DEBIT_VALUE if note_type == ElectronicNote.TYPE_DEBIT else ElectronicNote.ADJUSTMENT_RETURN
    )
    physical_return = bool(data.get("physical_return", False)) and note_type == ElectronicNote.TYPE_CREDIT
    if adjustment_kind in (ElectronicNote.ADJUSTMENT_DISCOUNT, ElectronicNote.ADJUSTMENT_PRICE_ADJUSTMENT) or note_type == ElectronicNote.TYPE_DEBIT:
        physical_return = False

    location = None
    location_id = data.get("location_id")
    if location_id:
        location = StorageLocation.objects.filter(pk=location_id, company=company, is_active=True).first()
        if not location:
            raise NoteError("La ubicación seleccionada no existe o está inactiva.", code="invalid_location", status_code=400)
    elif physical_return:
        location = invoice.location or StorageLocation.objects.filter(company=company, is_active=True).first()
        if not location:
            raise NoteError("Selecciona un almacén/ubicación para registrar la devolución física.", code="location_required", status_code=400)

    lines_input = data.get("lines") or []
    if not lines_input:
        raise NoteError("Agrega al menos una línea o concepto a la nota.", code="lines_required", status_code=400)

    with transaction.atomic():
        locked_invoice = SalesInvoice.objects.select_for_update().get(pk=invoice.pk)
        if instance is not None:
            locked_note = ElectronicNote.objects.select_for_update().get(pk=instance.pk)
            if locked_note.status not in (ElectronicNote.STATUS_DRAFT, ElectronicNote.STATUS_REJECTED):
                raise NoteError("Solo se pueden editar notas en borrador o rechazadas.", code="note_immutable", status_code=409)
        else:
            locked_note = None

        assert_invoice_allows_electronic_note(
            locked_invoice,
            note_type=note_type,
            adjustment_kind=adjustment_kind,
            refresh_remote=False,
        )
        summary = invoice_adjustment_summary(locked_invoice)
        if note_type == ElectronicNote.TYPE_CREDIT and adjustment_kind == ElectronicNote.ADJUSTMENT_FULL_CANCELLATION:
            if not summary["can_full_cancel"]:
                raise NoteError(
                    "Esta factura ya tiene notas crédito/débito previas; realiza una nota parcial sobre el saldo disponible.",
                    code="full_cancellation_blocked",
                    status_code=409,
                )

        source_lines_map = {str(line.id): line for line in locked_invoice.lines.prefetch_related("taxes").all()}
        balance_by_line = {item["line_id"]: item for item in summary["lines"]}

        prepared_lines = []
        for idx, item in enumerate(lines_input):
            src_id = str(item.get("source_line_id") or "").strip()
            src_line = source_lines_map.get(src_id) if src_id else None
            if src_id and not src_line:
                raise NoteError("Una de las líneas seleccionadas no pertenece a la factura original.", code="invalid_source_line", status_code=400)

            qty = Decimal(str(item.get("quantity") or 0))
            if qty <= Decimal("0"):
                raise NoteError("La cantidad debe ser mayor a cero.", code="invalid_quantity", status_code=400)

            if src_line and note_type == ElectronicNote.TYPE_CREDIT and (
                physical_return or adjustment_kind == ElectronicNote.ADJUSTMENT_RETURN
            ):
                avail_qty = Decimal(str(balance_by_line[src_id]["available_quantity"]))
                if qty > avail_qty + Decimal("0.0001"):
                    raise NoteError(
                        f"La cantidad para '{src_line.product_name}' ({qty}) supera el saldo disponible ({avail_qty}).",
                        code="quantity_exceeds_available",
                        status_code=400,
                    )

            taxes_list = item.get("taxes")
            if taxes_list is None and src_line is not None:
                taxes_list = [
                    {"tax_id": t.tax_id, "code": t.code, "name": t.name, "kind": t.kind, "rate": str(t.rate)}
                    for t in src_line.taxes.all()
                ]
            taxes_list = taxes_list or []
            iva_flag = company_is_iva_responsible(company)
            if iva_flag is False and any(_is_positive_iva_tax(t) for t in taxes_list):
                raise NoteError(
                    "El emisor está configurado como No responsable de IVA; no puede aplicar IVA mayor a 0% en esta nota.",
                    code="incompatible_tax_for_issuer",
                    status_code=400,
                )
            prepared_lines.append(
                {
                    "position": idx,
                    "source_line": src_line,
                    "variant_id": item.get("variant_id") or (src_line.variant_id if src_line else None),
                    "product_id": item.get("product_id") or (src_line.product_id if src_line else None),
                    "product_name": item.get("product_name") or (src_line.product_name if src_line else "Concepto"),
                    "variant_sku": item.get("variant_sku") or (src_line.variant_sku if src_line else ""),
                    "description": item.get("description") or (src_line.description if src_line else item.get("product_name") or "Ajuste"),
                    "unit_id": str(item.get("unit_id") or (src_line.unit_code if src_line else "70") or "70"),
                    "unit_code": str(item.get("unit_code") or (src_line.unit_code if src_line else "94") or "94"),
                    "unit_name": str(item.get("unit_name") or (src_line.unit_name if src_line else "Unidad") or "Unidad"),
                    "quantity": qty,
                    "unit_price": Decimal(str(item.get("unit_price") if item.get("unit_price") is not None else (src_line.unit_price if src_line else 0))),
                    "price_includes_tax": bool(item.get("price_includes_tax", src_line.price_includes_tax if src_line else False)),
                    "discount_type": item.get("discount_type") or "",
                    "discount_value": Decimal(str(item.get("discount_value") or 0)),
                    "taxes": taxes_list,
                }
            )

        money = _compute_note_money(prepared_lines)
        note_total = Decimal(str(money["total"]))
        if note_total <= Decimal("0.00"):
            raise NoteError("El total de la nota electrónica debe ser mayor a cero.", code="invalid_total", status_code=400)

        if note_type == ElectronicNote.TYPE_CREDIT:
            avail_amount = Decimal(str(summary["available_credit_amount"]))
            if note_total > avail_amount + Decimal("0.05"):
                raise NoteError(
                    f"El valor de la nota crédito (${note_total:,.0f}) supera el saldo disponible por acreditar (${avail_amount:,.0f}).",
                    code="amount_exceeds_available",
                    status_code=400,
                )

        inv_date = (locked_invoice.validated_at or locked_invoice.issued_at or locked_invoice.created_at)
        inv_date_only = timezone.localtime(inv_date).date() if timezone.is_aware(inv_date) else inv_date.date()
        default_op_type = 12 if note_type == ElectronicNote.TYPE_CREDIT else 14
        correction_code = str(data.get("correction_code") or ("2" if adjustment_kind == ElectronicNote.ADJUSTMENT_FULL_CANCELLATION else "1")).strip()
        correction_name = str(data.get("correction_name") or "").strip()
        if not correction_name:
            catalog = CREDIT_CORRECTION_FALLBACK if note_type == ElectronicNote.TYPE_CREDIT else DEBIT_CORRECTION_FALLBACK
            correction_name = next((c["name"] for c in catalog if c["code"] == correction_code), "Ajuste")

        fields = {
            "company": company,
            "environment": company.environment,
            "note_type": note_type,
            "adjustment_kind": adjustment_kind,
            "source_invoice": locked_invoice,
            "source_invoice_number": locked_invoice.fiscal_number or locked_invoice.display_number,
            "source_invoice_prefix": locked_invoice.prefix or "",
            "source_invoice_date": inv_date_only,
            "source_invoice_cufe": locked_invoice.cufe,
            "customer": locked_invoice.customer,
            "customer_name": locked_invoice.customer_name,
            "customer_dni": locked_invoice.customer_dni,
            "customer_snapshot": dict(locked_invoice.customer_snapshot or {}),
            "correction_code": correction_code,
            "correction_name": correction_name,
            "operation_type_id": int(data.get("operation_type_id") or default_op_type),
            "notes": str(data.get("notes") or "").strip(),
            "physical_return": physical_return,
            "location": location,
            "inventory_state": ElectronicNote.INVENTORY_PENDING if physical_return else ElectronicNote.INVENTORY_NA,
            "currency": locked_invoice.currency or "COP",
            "subtotal_gross": money["subtotal_gross"],
            "line_discount_total": money["line_discount_total"],
            "global_discount_total": money["global_discount_total"],
            "subtotal_net": money["subtotal_net"],
            "tax_total": money["tax_total"],
            "withholding_total": money.get("withholding_total", Decimal("0.00")),
            "total": money["total"],
        }

        if locked_note is None:
            note = ElectronicNote.objects.create(
                client_uuid=data.get("client_uuid") or uuid.uuid4(),
                created_by=actor,
                **fields,
            )
        else:
            for key, val in fields.items():
                setattr(locked_note, key, val)
            locked_note.version += 1
            locked_note.save()
            locked_note.lines.all().delete()
            note = locked_note

        for idx, (src, calc) in enumerate(zip(prepared_lines, money["lines"])):
            nline = ElectronicNoteLine.objects.create(
                note=note,
                source_line=src["source_line"],
                position=idx,
                variant_id=src["variant_id"],
                product_id=src["product_id"],
                product_name=src["product_name"],
                variant_sku=src["variant_sku"],
                description=src["description"],
                unit_id=src["unit_id"],
                unit_code=src["unit_code"],
                unit_name=src["unit_name"],
                quantity=calc["quantity"],
                unit_price=src["unit_price"],
                net_unit_price=calc["net_unit_price"],
                price_includes_tax=src["price_includes_tax"],
                discount_type=src["discount_type"],
                discount_value=src["discount_value"],
                discount_amount=calc["discount_amount"],
                global_discount_amount=calc["global_discount_amount"],
                subtotal=calc["net_amount"],
                tax_total=calc["tax_amount"],
                total=calc["total"],
            )
            for tax in calc["taxes"]:
                ElectronicNoteLineTax.objects.create(
                    line=nline,
                    tax_id=str(tax["tax_id"]),
                    code=str(tax.get("code") or ""),
                    name=str(tax.get("name") or "Impuesto"),
                    kind=str(tax.get("kind") or "percent"),
                    rate=Decimal(str(tax["rate"])),
                    taxable_base=tax["taxable_base"],
                    amount=tax["amount"],
                )
    return note


def _is_note_resolution_active(item: dict) -> bool:
    for key in ("active", "is_active"):
        if key in item:
            val = item.get(key)
            if isinstance(val, bool):
                return val
            if val in (0, "0", "false", "False", None, ""):
                return False
            try:
                return int(val) != 0
            except (TypeError, ValueError):
                return str(val).strip().lower() in ("true", "yes", "active", "activa")
    return True


def _is_note_resolution_usable(item: dict, *, target_type_id: int, today) -> bool:
    from .fiscal import _parse_date

    if not isinstance(item, dict) or not _is_note_resolution_active(item):
        return False
    try:
        doc_type = int(item.get("type_document_id") or item.get("document_type_id") or 0)
    except (TypeError, ValueError):
        doc_type = 0
    if doc_type != target_type_id:
        return False
    res_num = str(item.get("resolution_number") or "").strip()
    if not res_num:
        return False
    start = _parse_date(item.get("date_from"))
    end = _parse_date(item.get("date_up"))
    if start and today < start:
        return False
    if end and today > end:
        return False
    try:
        range_up = int(item.get("range_up") or 0)
        initial_number = int(item.get("initial_number") or 0)
    except (TypeError, ValueError):
        range_up, initial_number = 0, 0
    if range_up > 0 and initial_number > range_up:
        return False
    return True


def resolve_note_resolution(company, note_type: str, *, allow_remote: bool = True) -> dict:
    """Obtiene resolution_number y prefix activos para Nota Crédito (5) o Nota Débito (4).

    Revisa primero snapshots exitosos del tipo específico y luego cualquier snapshot de
    resoluciones de la misma empresa y ambiente. Si no encuentra resolución vigente,
    consulta `/resolutions` con paginación amplia (`limit=100`) y cachea el resultado.
    """
    from .fiscal import _normalize_resolution
    from .models import NumberingRangeSnapshot

    target_type_id = 5 if note_type == ElectronicNote.TYPE_CREDIT else 4
    today = timezone.localdate()

    # 1. Buscar en snapshots exitosos (primero los del tipo exacto, luego cualquier snapshot de resoluciones)
    base_qs = NumberingRangeSnapshot.objects.filter(
        company=company,
        environment=company.environment,
        kind=NumberingRangeSnapshot.KIND_RESOLUTIONS,
        success=True,
    )
    typed_snaps = list(base_qs.filter(document_type=target_type_id).order_by("-fetched_at", "-id")[:5])
    other_snaps = list(base_qs.exclude(document_type=target_type_id).order_by("-fetched_at", "-id")[:10])
    for snapshot in [*typed_snaps, *other_snaps]:
        if not isinstance(snapshot.payload, dict):
            continue
        for item in snapshot.payload.get("resolutions") or []:
            if _is_note_resolution_usable(item, target_type_id=target_type_id, today=today):
                return {
                    "resolution_number": str(item.get("resolution_number") or "").strip(),
                    "prefix": str(item.get("prefix") or "").strip(),
                    "type_document_id": target_type_id,
                    "source": "snapshot",
                }

    if not allow_remote:
        return {"resolution_number": "", "prefix": "", "type_document_id": target_type_id, "source": "missing"}

    connection, link = _connection(company)
    if not connection or not connection.enabled:
        return {"resolution_number": "", "prefix": "", "type_document_id": target_type_id, "source": "missing"}
    token = decrypt_secret(connection.encrypted_access_token)
    client_uuid = (link.matias_client_uuid if link else "") or ""

    query_variants = [
        {"active": 1, "limit": 100, **({"client_uuid": client_uuid} if client_uuid else {})},
        {"limit": 100, **({"client_uuid": client_uuid} if client_uuid else {})},
    ]
    for params in query_variants:
        ep = f"/resolutions?{urlencode(params)}"
        resp = matias_request(connection, ep, method="GET", token=token, timeout=15)
        if not resp.get("ok"):
            continue
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        rows = (data.get("dataRecords") or {}).get("data") or data.get("data") or []
        matching = [
            item for item in rows
            if _is_note_resolution_usable(item, target_type_id=target_type_id, today=today)
        ]
        if matching:
            normalized_list = []
            for item in matching:
                norm = _normalize_resolution(item)
                norm["active"] = True
                if not norm.get("type_document_id"):
                    norm["type_document_id"] = target_type_id
                normalized_list.append(norm)
            NumberingRangeSnapshot.objects.create(
                company=company,
                environment=company.environment,
                document_type=target_type_id,
                kind=NumberingRangeSnapshot.KIND_RESOLUTIONS,
                payload={"resolutions": normalized_list},
                success=True,
            )
            chosen = normalized_list[0]
            return {
                "resolution_number": str(chosen.get("resolution_number") or "").strip(),
                "prefix": str(chosen.get("prefix") or "").strip(),
                "type_document_id": target_type_id,
                "source": "provider",
            }
    return {"resolution_number": "", "prefix": "", "type_document_id": target_type_id, "source": "missing"}


def build_note_matias_payload(note: ElectronicNote, *, idempotency_key: str = "", resolution_number: str = "") -> dict:
    """Construye el JSON oficial MATIAS UBL 2.1 para Nota Crédito (5 / 91) o Nota Débito (4 / 92)."""
    if note.source_invoice_id:
        assert_invoice_allows_electronic_note(
            note.source_invoice,
            note_type=note.note_type,
            adjustment_kind=note.adjustment_kind,
            refresh_remote=False,
        )
    matias_money = build_stored_matias_money(note)
    type_document_id = 5 if note.note_type == ElectronicNote.TYPE_CREDIT else 4
    default_op = 12 if note.note_type == ElectronicNote.TYPE_CREDIT else 14
    op_type_id = note.operation_type_id or default_op

    inv_date = note.source_invoice_date or timezone.localdate()
    payload = {
        "uuid": str(idempotency_key or note.client_uuid),
        "type_document_id": type_document_id,
        "operation_type_id": op_type_id,
        "graphic_representation": 0,
        "send_email": 0,
        "notes": note.notes or note.correction_name or "Ajuste de factura electrónica",
        "discrepancy_response": {
            "reference_id": note.source_invoice_number,
            "response_id": str(note.correction_code or "1"),
        },
        "billing_reference": {
            "number": note.source_invoice_number,
            "date": inv_date.strftime("%Y-%m-%d"),
            "uuid": note.source_invoice_cufe,
        },
        "payments": [
            {
                "payment_method_id": 1,
                "means_payment_id": 10,
                "value_paid": f"{Decimal(str(note.total)):.2f}",
            }
        ],
        "lines": matias_money["lines"],
        "legal_monetary_totals": matias_money["legal_monetary_totals"],
    }
    customer_payload = _build_customer(note)
    if str(customer_payload.get("dni") or "") != "222222222222":
        payload["customer"] = customer_payload
    if resolution_number:
        payload["resolution_number"] = str(resolution_number)
    if note.prefix:
        payload["prefix"] = note.prefix
    if matias_money.get("tax_totals"):
        payload["tax_totals"] = matias_money["tax_totals"]
    return payload
