from __future__ import annotations

import uuid
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from urllib.parse import urlencode

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.billing.models import SubscriptionModuleBalance
from apps.companies.models import Company
from apps.dian.fiscal_engine import classify_matias_response, extract_matias_error_message, query_matias_status
from apps.dian.matias_service import decrypt_secret, matias_request
from apps.inventory import stock_services
from apps.inventory.models import StockMovement, StorageLocation
from apps.invoicing import emission as invoicing_emission
from apps.invoicing import fiscal as invoicing_fiscal
from apps.invoicing import notes as invoicing_notes
from apps.invoicing import notes_emission as invoicing_notes_emission
from apps.invoicing.models import ElectronicNote, ElectronicNoteEmissionAttempt, NumberingRangeSnapshot

from .models import (
    PosFiscalEmissionAttempt,
    PosPaymentMethod,
    PosRefund,
    PosRegister,
    PosReturn,
    PosReturnFiscalAttempt,
    PosReturnLine,
    PosSale,
    PosSaleAudit,
    PosShift,
)
from .services import PosError


# Contrato oficial MATIAS API UBL 2.1 para notas de ajuste de P.O.S. Electrónico:
# - 94: Nota Crédito P.O.S. Electrónico (CUDE-SHA384)
# - 93: Nota Débito P.O.S. Electrónico (CUDE-SHA384)
# NUNCA se permite fallback a DPOS (20), FEV (7), notas FEV (5/4), DS (11), NAS (15) ni cine (25).
POS_NOTE_TYPE_CREDIT = 94
POS_NOTE_TYPE_DEBIT = 93
POS_NOTE_TYPE_BY_KIND = {
    PosReturn.NOTE_CREDIT: POS_NOTE_TYPE_CREDIT,
    PosReturn.NOTE_DEBIT: POS_NOTE_TYPE_DEBIT,
}
POS_NOTE_PREFIXES_BY_KIND = {
    PosReturn.NOTE_CREDIT: ("NCPE", "NCP"),
    PosReturn.NOTE_DEBIT: ("NDPE", "NDP"),
}
POS_NOTE_FORBIDDEN_DOC_TYPES = {4, 5, 7, 11, 15, 20, 25}


def _q2(value: Decimal | str | int | float) -> Decimal:
    return Decimal(str(value or "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _q3(value: Decimal | str | int | float) -> Decimal:
    return Decimal(str(value or "0")).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)


def get_sale_return_availability(sale: PosSale) -> dict[str, Any]:
    """Calcula cantidades y montos disponibles por línea considerando devoluciones previas o en conciliación."""
    prior_returns = PosReturn.objects.filter(original_sale=sale).exclude(commercial_status="cancelled")
    prior_credit_total = (
        prior_returns.filter(note_kind=PosReturn.NOTE_CREDIT)
        .exclude(fiscal_status=PosSale.FISCAL_REJECTED)
        .aggregate(t=Sum("total"))["t"]
        or Decimal("0.00")
    )
    returned_by_line = {
        str(row["original_line_id"]): Decimal(str(row["qty"] or 0))
        for row in PosReturnLine.objects.filter(
            pos_return__original_sale=sale,
            pos_return__note_kind=PosReturn.NOTE_CREDIT,
        )
        .exclude(pos_return__commercial_status="cancelled")
        .exclude(pos_return__fiscal_status=PosSale.FISCAL_REJECTED)
        .values("original_line_id")
        .annotate(qty=Sum("quantity"))
    }
    lines_avail = []
    for l in sale.lines.all():
        used = returned_by_line.get(str(l.id), Decimal("0.000"))
        avail = max(Decimal("0.000"), l.quantity - used)
        lines_avail.append(
            {
                "line_id": str(l.id),
                "product_name": l.product_name,
                "variant_sku": l.variant_sku,
                "sold_quantity": str(l.quantity),
                "returned_quantity": str(used),
                "available_quantity": str(avail),
                "unit_total": f"{(l.total / l.quantity) if l.quantity > 0 else l.total:.2f}",
            }
        )
    from apps.receivables.models import ReceivableAccount

    rec_acc = None
    if sale.sales_invoice_id:
        rec_acc = ReceivableAccount.objects.filter(invoice_id=sale.sales_invoice_id).first()
    if not rec_acc:
        rec_acc = ReceivableAccount.objects.filter(pos_sale_id=sale.id).first()

    is_credit_sale = bool(rec_acc) or (sale.credit_total or Decimal("0.00")) > Decimal("0.00")
    if rec_acc:
        real_paid_total = rec_acc.initial_cash_paid + rec_acc.paid_total
        receivable_balance_due = rec_acc.balance_due
    else:
        real_paid_total = sale.paid_total or Decimal("0.00")
        receivable_balance_due = sale.credit_total or Decimal("0.00")

    prior_refunded_total = (
        prior_returns.filter(note_kind=PosReturn.NOTE_CREDIT)
        .exclude(fiscal_status=PosSale.FISCAL_REJECTED)
        .aggregate(t=Sum("refunded_total"))["t"]
        or Decimal("0.00")
    )
    max_refundable_amount = max(Decimal("0.00"), real_paid_total - prior_refunded_total)

    return {
        "sale_id": str(sale.id),
        "sale_total": f"{sale.total:.2f}",
        "prior_credit_total": f"{prior_credit_total:.2f}",
        "available_credit_amount": f"{max(Decimal('0.00'), sale.total - prior_credit_total):.2f}",
        "is_credit_sale": is_credit_sale,
        "real_paid_total": f"{real_paid_total:.2f}",
        "prior_refunded_total": f"{prior_refunded_total:.2f}",
        "max_refundable_amount": f"{max_refundable_amount:.2f}",
        "receivable_balance_due": f"{receivable_balance_due:.2f}",
        "lines": lines_avail,
    }


def _next_return_number(company: Company) -> str:
    count = PosReturn.objects.filter(company=company, environment=company.environment).exclude(return_number="").count()
    n = count + 1
    while True:
        code = f"DEV-{n:06d}"
        if not PosReturn.objects.filter(company=company, environment=company.environment, return_number=code).exists():
            return code
        n += 1


def _coerce_doc_type_id(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _is_resolution_active(item: dict[str, Any]) -> bool:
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


def _is_resolution_usable(item: dict[str, Any], *, today) -> bool:
    if not isinstance(item, dict) or not _is_resolution_active(item):
        return False
    if not str(item.get("resolution_number") or "").strip():
        return False
    start = invoicing_fiscal._parse_date(item.get("date_from"))
    end = invoicing_fiscal._parse_date(item.get("date_up"))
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


def _prefix_rank(prefix: str, target_prefixes: tuple[str, ...]) -> int:
    pref_up = prefix.strip().upper()
    for idx, tp in enumerate(target_prefixes):
        if pref_up.startswith(tp):
            return idx
    return len(target_prefixes)


def _pick_pos_note_resolution(
    resolutions: list[Any],
    note_kind: str,
    *,
    today,
    source: str,
) -> dict[str, Any] | None:
    expected_type_id = POS_NOTE_TYPE_BY_KIND[note_kind]
    target_prefixes = POS_NOTE_PREFIXES_BY_KIND[note_kind]
    usable = [item for item in (resolutions or []) if _is_resolution_usable(item, today=today)]

    # Paso 1: coincidencia estricta por type_document_id oficial MATIAS (94 crédito / 93 débito).
    exact_matches = [
        item
        for item in usable
        if _coerce_doc_type_id(item.get("type_document_id") or item.get("document_type_id")) == expected_type_id
    ]
    if exact_matches:
        exact_matches.sort(key=lambda r: _prefix_rank(str(r.get("prefix") or ""), target_prefixes))
        chosen = exact_matches[0]
        return {
            "type_document_id": expected_type_id,
            "resolution_number": str(chosen.get("resolution_number") or "").strip(),
            "prefix": str(chosen.get("prefix") or "").strip(),
            "source_type_document_id": expected_type_id,
            "source": source,
        }

    # Paso 2: coincidencia por prefijo oficial NCPE/NCP (crédito) o NDPE/NDP (débito)
    # excluyendo explícitamente DPOS (20), FEV (7), notas FEV (5/4), DS (11), NAS (15) y cine (25).
    prefix_matches = []
    for item in usable:
        td = _coerce_doc_type_id(item.get("type_document_id") or item.get("document_type_id"))
        if td in POS_NOTE_FORBIDDEN_DOC_TYPES:
            continue
        pref_up = str(item.get("prefix") or "").strip().upper()
        if pref_up and any(pref_up.startswith(tp) for tp in target_prefixes):
            prefix_matches.append((item, td))
    if prefix_matches:
        prefix_matches.sort(key=lambda pair: _prefix_rank(str(pair[0].get("prefix") or ""), target_prefixes))
        chosen, source_td = prefix_matches[0]
        return {
            "type_document_id": expected_type_id,
            "resolution_number": str(chosen.get("resolution_number") or "").strip(),
            "prefix": str(chosen.get("prefix") or "").strip(),
            "source_type_document_id": source_td,
            "source": source,
        }
    return None


def _pos_note_resolution_missing_error(note_kind: str, environment: str, *, for_retry: bool = False) -> PosError:
    label = "Nota Crédito P.O.S. (94 / NCPE)" if note_kind == PosReturn.NOTE_CREDIT else "Nota Débito P.O.S. (93 / NDPE)"
    action = "reintentar esta nota POS" if for_retry else "confirmar esta devolución o nota POS"
    return PosError(
        f"No existe una resolución fiscal activa compatible para {label} en esta empresa y ambiente ({environment}). "
        "No se puede usar una resolución DPOS (tipo 20) para notas POS. "
        f"Configura o sincroniza una resolución NCPE/NDPE antes de {action}.",
        code="pos_note_resolution_missing",
        status_code=409,
    )


def resolve_active_pos_note_resolution(
    company: Company,
    environment: str,
    note_kind: str,
    *,
    allow_remote: bool = True,
) -> dict[str, Any]:
    """Resuelve centralmente tipo (94/93), prefijo y resolución para notas POS por empresa y ambiente.

    Nunca hace fallback a DPOS (20), al registro de caja ni a pos_config.pos_resolution_number.
    """
    if note_kind not in POS_NOTE_TYPE_BY_KIND:
        raise PosError("Tipo de nota POS inválido.", code="invalid_pos_note_kind", status_code=400)

    expected_type_id = POS_NOTE_TYPE_BY_KIND[note_kind]
    today = timezone.localdate()

    snaps = NumberingRangeSnapshot.objects.filter(
        company=company,
        environment=environment,
        kind=NumberingRangeSnapshot.KIND_RESOLUTIONS,
        success=True,
    ).order_by("-fetched_at", "-id")
    for snap in snaps:
        picked = _pick_pos_note_resolution(
            (snap.payload or {}).get("resolutions") or [],
            note_kind,
            today=today,
            source="snapshot",
        )
        if picked:
            return picked

    if allow_remote and environment == company.environment:
        try:
            connection, link = invoicing_emission._connection(company)
            token = decrypt_secret(connection.encrypted_access_token)
            params: dict[str, Any] = {"active": 1, "limit": 100}
            if link and link.matias_client_uuid:
                params["client_uuid"] = link.matias_client_uuid
            resp = matias_request(connection, f"/resolutions?{urlencode(params)}", method="GET", token=token, timeout=15)
            if resp.get("ok"):
                data = resp.get("data") or {}
                rows = (data.get("dataRecords") or {}).get("data") or data.get("data") or []
                picked = _pick_pos_note_resolution(rows, note_kind, today=today, source="provider")
                if picked:
                    target_prefixes = POS_NOTE_PREFIXES_BY_KIND[note_kind]
                    normalized_to_cache = []
                    for item in rows:
                        if not _is_resolution_usable(item, today=today):
                            continue
                        td = _coerce_doc_type_id(item.get("type_document_id") or item.get("document_type_id"))
                        pref_up = str(item.get("prefix") or "").strip().upper()
                        is_exact = td == expected_type_id
                        is_pref_match = td not in POS_NOTE_FORBIDDEN_DOC_TYPES and bool(pref_up) and any(
                            pref_up.startswith(tp) for tp in target_prefixes
                        )
                        if is_exact or is_pref_match:
                            normalized = invoicing_fiscal._normalize_resolution(item)
                            if normalized["type_document_id"] == 0:
                                normalized["type_document_id"] = expected_type_id
                            normalized["active"] = True
                            normalized_to_cache.append(normalized)
                    if normalized_to_cache:
                        NumberingRangeSnapshot.objects.create(
                            company=company,
                            environment=environment,
                            document_type=expected_type_id,
                            kind=NumberingRangeSnapshot.KIND_RESOLUTIONS,
                            payload={"resolutions": normalized_to_cache},
                            success=True,
                        )
                    return picked
        except Exception:
            pass

    return {
        "type_document_id": expected_type_id,
        "resolution_number": "",
        "prefix": "",
        "source_type_document_id": None,
        "source": "missing",
    }


def build_pos_note_payload(
    pos_return: PosReturn,
    *,
    resolved_resolution: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Construye payload oficial MATIAS para Nota Crédito POS (94) o Nota Débito POS (93)."""
    sale = pos_return.original_sale
    is_credit = pos_return.note_kind == PosReturn.NOTE_CREDIT
    type_doc_id = POS_NOTE_TYPE_CREDIT if is_credit else POS_NOTE_TYPE_DEBIT
    op_type_id = 11 if is_credit else 14

    matias_lines = []
    tax_groups: dict[tuple[str, str], dict[str, Any]] = {}
    for line in pos_return.lines.all():
        qty_str = f"{line.quantity:.3f}".rstrip("0").rstrip(".") or "1"
        unit_id = "70"
        if line.product_id and line.product and line.product.unit_id and line.product.unit.matias_unit_id:
            unit_id = str(line.product.unit.matias_unit_id)
        line_tax_totals = []
        ratio = line.quantity
        for t in line.taxes_snapshot or []:
            rate = Decimal(str(t.get("rate") or 0))
            t_amt = _q2(line.net_amount * rate / Decimal("100")) if t.get("kind", "percent") == "percent" else _q2(Decimal(str(t.get("fixed_amount") or 0)) * ratio)
            line_tax_totals.append(
                {
                    "tax_id": str(t.get("tax_id") or "1"),
                    "tax_amount": float(t_amt),
                    "taxable_amount": float(_q2(line.net_amount)),
                    "percent": float(rate),
                }
            )
            key = (str(t.get("tax_id") or "1"), f"{rate:.4f}")
            bucket = tax_groups.setdefault(
                key,
                {"tax_id": str(t.get("tax_id") or "1"), "tax_amount": Decimal("0.00"), "taxable_amount": Decimal("0.00"), "percent": float(rate)},
            )
            bucket["tax_amount"] += t_amt
            bucket["taxable_amount"] += _q2(line.net_amount)

        net_unit = line.net_amount / line.quantity if line.quantity > 0 else line.unit_price
        lp = {
            "invoiced_quantity": qty_str,
            "quantity_units_id": unit_id,
            "line_extension_amount": f"{_q2(line.net_amount):.2f}",
            "free_of_charge_indicator": False,
            "description": line.product_name[:300],
            "code": (line.variant_sku or str(line.variant_id or line.id))[:50],
            "type_item_identifications_id": "4",
            "reference_price_id": "1",
            "price_amount": f"{net_unit:.4f}",
            "base_quantity": qty_str,
        }
        if line_tax_totals:
            lp["tax_totals"] = line_tax_totals
        matias_lines.append(lp)

    payments = [
        {
            "payment_method_id": 1,
            "means_payment_id": ref.payment_method.means_payment_id,
            "value_paid": f"{_q2(ref.amount):.2f}",
        }
        for ref in pos_return.refunds.exclude(status=PosRefund.STATUS_REVERSED)
    ] or [{"payment_method_id": 1, "means_payment_id": 10, "value_paid": f"{_q2(pos_return.total):.2f}"}]

    cashier_name = (
        f"{getattr(pos_return.cashier, 'first_name', '')} {getattr(pos_return.cashier, 'last_name', '')}".strip()
        or getattr(pos_return.cashier, "email", "Cajero POS")
    )
    orig_date = (sale.fiscal_validated_at or sale.confirmed_at or sale.created_at).date().isoformat()
    orig_num = pos_return.original_fiscal_number or sale.fiscal_number or sale.sale_number

    # FAU02 / contrato MATIAS: tax_exclusive_amount es la suma de bases gravables
    # (cada línea con impuestos contada una sola vez; "0.00" cuando no hay impuestos).
    tax_exclusive_amount = sum(
        (Decimal(str(lp["line_extension_amount"])) for lp in matias_lines if lp.get("tax_totals")),
        Decimal("0.00"),
    )

    from .checkout_services import build_pos_customer_payload

    payload: dict[str, Any] = {
        "uuid": str(pos_return.document_uuid),
        "type_document_id": type_doc_id,
        "operation_type_id": op_type_id,
        "graphic_representation": 0,
        "send_email": 0,
        "payments": payments,
        "document_signature": {"cashier": cashier_name[:120], "seller": cashier_name[:120]},
        "customer": build_pos_customer_payload(sale),
        "discrepancy_response": {
            "reference_id": orig_num,
            "response_id": str(pos_return.reason_code or ("1" if is_credit else "9")),
        },
        "billing_reference": {
            "number": orig_num,
            "date": orig_date,
            "uuid": pos_return.original_cude or sale.cude,
            "scheme_name": "CUDE-SHA384",
        },
        "lines": matias_lines,
        "legal_monetary_totals": {
            "line_extension_amount": f"{_q2(pos_return.subtotal_net):.2f}",
            "tax_exclusive_amount": f"{_q2(tax_exclusive_amount):.2f}",
            "tax_inclusive_amount": f"{_q2(pos_return.total):.2f}",
            "payable_amount": float(_q2(pos_return.total)),
        },
    }
    if tax_groups:
        payload["tax_totals"] = [
            {
                "tax_id": b["tax_id"],
                "tax_amount": float(_q2(b["tax_amount"])),
                "taxable_amount": float(_q2(b["taxable_amount"])),
                "percent": b["percent"],
            }
            for b in tax_groups.values()
        ]
    resolved = (
        resolved_resolution
        if resolved_resolution is not None
        else resolve_active_pos_note_resolution(pos_return.company, pos_return.environment, pos_return.note_kind)
    )
    payload["type_document_id"] = int(resolved.get("type_document_id") or type_doc_id)
    res_num = str(resolved.get("resolution_number") or "").strip()
    note_pref = str(resolved.get("prefix") or "").strip()
    if note_pref:
        payload["prefix"] = note_pref
    if res_num:
        payload["resolution_number"] = res_num
    if pos_return.notes:
        payload["notes"] = pos_return.notes
    return payload


def confirm_pos_return_inventory(pos_return: PosReturn, actor=None) -> PosReturn:
    """Registra una sola entrada de inventario en Kardex tras validación fiscal."""
    pos_return = PosReturn.objects.get(id=pos_return.id)
    if not pos_return.return_to_inventory or pos_return.inventory_status == PosReturn.INV_RETURNED:
        return pos_return

    key = uuid.uuid5(uuid.NAMESPACE_URL, f"pos-return-stock:{pos_return.id}")
    existing = StockMovement.objects.filter(company=pos_return.company, idempotency_key=key).first()
    if existing and existing.status == StockMovement.CONFIRMED:
        PosReturn.objects.filter(id=pos_return.id).update(
            inventory_status=PosReturn.INV_RETURNED,
            inventory_movement=existing,
            updated_at=timezone.now(),
        )
        return PosReturn.objects.get(id=pos_return.id)

    loc_id = pos_return.target_location_id or pos_return.register.location_id or pos_return.establishment.default_location_id
    lines = [
        {"variant": l.variant_id, "location": loc_id, "quantity": l.quantity}
        for l in pos_return.lines.all()
        if l.variant_id and l.quantity > 0
    ]
    if not lines:
        return pos_return

    with transaction.atomic():
        locked = PosReturn.objects.select_for_update().get(id=pos_return.id)
        mv = stock_services.create_draft(
            company=pos_return.company,
            actor=actor or pos_return.cashier,
            data={
                "movement_type": StockMovement.IN,
                "reason": f"Devolución POS ({locked.get_item_condition_display()})",
                "reference": locked.fiscal_number or locked.return_number,
                "observations": f"Entrada por devolución {locked.return_number} (venta {locked.original_sale.sale_number})",
                "idempotency_key": key,
                "lines": lines,
            },
        )
        if mv.status == StockMovement.DRAFT:
            stock_services.confirm(
                company=pos_return.company,
                tenant=pos_return.company.tenant,
                movement_id=mv.pk,
                actor=actor or pos_return.cashier,
                audit=lambda _m: None,
            )
        locked.inventory_status = PosReturn.INV_RETURNED
        locked.inventory_movement = mv
        locked.save(update_fields=["inventory_status", "inventory_movement", "updated_at"])
    return PosReturn.objects.get(id=pos_return.id)


def _consume_return_quota(pos_return: PosReturn):
    with transaction.atomic():
        locked = PosReturn.objects.select_for_update().get(id=pos_return.id)
        if locked.quota_state == "consumed" or not locked.quota_balance_id:
            return
        balance = SubscriptionModuleBalance.objects.select_for_update().get(pk=locked.quota_balance_id)
        if locked.quota_state == "reserved":
            balance.committed_documents = max(balance.committed_documents - 1, 0)
        balance.consumed_documents += 1
        balance.save(update_fields=["committed_documents", "consumed_documents", "updated_at"])
        PosReturn.objects.filter(id=locked.id).update(quota_state="consumed", updated_at=timezone.now())
        try:
            from apps.subscriptions.matias_quota_service import sync_subscription_counters_from_balance

            sync_subscription_counters_from_balance(locked.company)
        except Exception:
            pass


def _release_pos_return_quota(ret: PosReturn) -> None:
    if not ret.quota_balance_id:
        return
    with transaction.atomic():
        locked = PosReturn.objects.select_for_update().get(id=ret.id)
        if locked.quota_state != "reserved" or not locked.quota_balance_id:
            return
        balance = SubscriptionModuleBalance.objects.select_for_update().get(pk=locked.quota_balance_id)
        balance.committed_documents = max(balance.committed_documents - 1, 0)
        balance.save(update_fields=["committed_documents", "updated_at"])
        PosReturn.objects.filter(id=locked.id).update(quota_state="released", updated_at=timezone.now())


def confirm_pos_return(
    *,
    company: Company,
    sale_id: str,
    register_id: str,
    user,
    idempotency_key: str,
    operation_kind: str = PosReturn.OP_PARTIAL_RETURN,
    reason_code: str = "1",
    reason_label: str = "",
    notes: str = "",
    lines_input: list[dict[str, Any]] | None = None,
    return_to_inventory: bool = True,
    item_condition: str = PosReturn.COND_GOOD,
    target_location_id: int | None = None,
    refunds_input: list[dict[str, Any]] | None = None,
    confirm_refund_now: bool = True,
    simulate: bool = False,
    simulation_scenario: str = "success",
) -> dict[str, Any]:
    try:
        idem_uuid = uuid.UUID(str(idempotency_key))
    except Exception:
        raise PosError("Identificador de idempotencia inválido.", code="invalid_idempotency_key")

    existing = PosReturn.objects.filter(company=company, idempotency_key=idem_uuid).first()
    if existing:
        return {"pos_return": existing, "idempotent_replay": True}

    note_kind = PosReturn.NOTE_DEBIT if operation_kind == PosReturn.OP_DEBIT_INCREASE else PosReturn.NOTE_CREDIT
    if operation_kind in {PosReturn.OP_DISCOUNT, PosReturn.OP_DEBIT_INCREASE}:
        return_to_inventory = False
        item_condition = PosReturn.COND_NONE

    # Pre-validación de resolución fiscal NCPE/NDPE fuera de la transacción atómica
    # (sin bloquear caja/venta, sin reservar cupo, sin tocar reintegro ni inventario).
    resolved_pos_note_res: dict[str, Any] | None = None
    resolved_fev_note_res: dict[str, Any] | None = None
    sale_meta = (
        PosSale.objects.only("id", "document_mode", "sales_invoice_id", "commercial_status", "fiscal_status")
        .filter(id=sale_id, company=company, environment=company.environment)
        .first()
    )
    if (
        sale_meta
        and sale_meta.commercial_status == PosSale.COMMERCIAL_CONFIRMED
        and sale_meta.fiscal_status == PosSale.FISCAL_ACCEPTED
    ):
        if sale_meta.document_mode == "fev" and sale_meta.sales_invoice_id:
            target_note_type = (
                ElectronicNote.TYPE_CREDIT if note_kind == PosReturn.NOTE_CREDIT else ElectronicNote.TYPE_DEBIT
            )
            if simulate:
                resolved_fev_note_res = {
                    "resolution_number": "18760000001",
                    "prefix": "NC" if target_note_type == ElectronicNote.TYPE_CREDIT else "ND",
                }
            else:
                resolved_fev_note_res = invoicing_notes.resolve_note_resolution(company, target_note_type)
                if not resolved_fev_note_res.get("resolution_number"):
                    label = "Nota Crédito electrónica (NCFE)" if target_note_type == ElectronicNote.TYPE_CREDIT else "Nota Débito electrónica (NDFE)"
                    raise PosError(
                        f"No existe una resolución fiscal activa para {label} en esta empresa y ambiente ({company.environment}). "
                        "Configura o sincroniza la resolución de notas electrónicas antes de confirmar la devolución.",
                        code="note_resolution_missing",
                        status_code=409,
                    )
        else:
            resolved_pos_note_res = resolve_active_pos_note_resolution(company, company.environment, note_kind)
            if not simulate and not resolved_pos_note_res.get("resolution_number"):
                raise _pos_note_resolution_missing_error(note_kind, company.environment)

    attempt_id = None
    fev_note_attempt_id = None

    with transaction.atomic():
        sale = (
            PosSale.objects.select_for_update()
            .select_related("sales_invoice", "register", "establishment", "shift")
            .prefetch_related("lines__taxes")
            .filter(id=sale_id, company=company, environment=company.environment)
            .first()
        )
        if not sale:
            raise PosError("Venta original no encontrada.", code="sale_not_found", status_code=404)
        if sale.commercial_status != PosSale.COMMERCIAL_CONFIRMED or sale.fiscal_status != PosSale.FISCAL_ACCEPTED:
            raise PosError(
                "Solo puedes crear devoluciones o notas de ajuste sobre ventas confirmadas y aceptadas fiscalmente.",
                code="sale_fiscal_not_accepted",
                status_code=409,
            )

        if sale.document_mode == "fev" and sale.sales_invoice_id:
            try:
                invoicing_notes.assert_invoice_allows_electronic_note(sale.sales_invoice)
            except invoicing_notes.NoteError as exc:
                raise PosError(str(exc), code=exc.code, status_code=exc.status_code)

        register = (
            PosRegister.objects.select_related("establishment")
            .filter(id=register_id, company=company, environment=company.environment, is_active=True)
            .first()
        )
        if not register:
            raise PosError("Caja POS activa no encontrada.", code="register_not_found", status_code=404)

        shift = (
            PosShift.objects.select_for_update()
            .filter(company=company, environment=company.environment, register=register, status=PosShift.STATUS_OPEN)
            .first()
        )
        if not shift:
            raise PosError("Debes tener un turno abierto en la caja para registrar devoluciones.", code="shift_closed", status_code=409)

        # Validar ubicación de destino físico si regresa al inventario
        resolved_loc = None
        if return_to_inventory:
            if item_condition in {PosReturn.COND_DAMAGED, PosReturn.COND_DEFECTIVE}:
                qs = StorageLocation.objects.filter(company=company, is_active=True, is_sellable=False)
                resolved_loc = qs.filter(id=target_location_id).first() if target_location_id else qs.first()
                if not resolved_loc:
                    raise PosError(
                        "No existe una ubicación no vendible / cuarentena configurada para mercancía dañada o defectuosa.",
                        code="non_sellable_location_required",
                    )
            else:
                loc_candidate_id = target_location_id or register.location_id or register.establishment.default_location_id
                resolved_loc = StorageLocation.objects.filter(company=company, id=loc_candidate_id, is_active=True).first()
                if not resolved_loc:
                    raise PosError("Ubicación de retorno al inventario no encontrada.", code="location_required")

        avail_info = get_sale_return_availability(sale)
        avail_map = {row["line_id"]: Decimal(row["available_quantity"]) for row in avail_info["lines"]}
        sale_lines_map = {str(l.id): l for l in sale.lines.all()}

        if operation_kind in {PosReturn.OP_FULL_RETURN, PosReturn.OP_VOID} and not lines_input:
            lines_input = [
                {"original_line_id": str(l.id), "quantity": str(avail_map.get(str(l.id), Decimal("0")))}
                for l in sale.lines.all()
                if avail_map.get(str(l.id), Decimal("0")) > Decimal("0")
            ]

        if not lines_input:
            raise PosError("Selecciona al menos un producto o valor para la operación.", code="lines_required")

        built_lines = []
        subtotal_net = Decimal("0.00")
        tax_total = Decimal("0.00")
        grand_total = Decimal("0.00")

        for idx, raw_l in enumerate(lines_input):
            orig_id = str(raw_l.get("original_line_id") or "")
            orig_line = sale_lines_map.get(orig_id)
            if not orig_line:
                raise PosError("Línea de venta original no encontrada.", code="line_not_found")
            qty = _q3(raw_l.get("quantity") or 0)
            if qty <= Decimal("0.000"):
                continue

            if note_kind == PosReturn.NOTE_CREDIT:
                avail_qty = avail_map.get(orig_id, Decimal("0.000"))
                if qty > avail_qty:
                    raise PosError(
                        f"Cantidad a devolver ({qty}) supera el disponible ({avail_qty}) para {orig_line.product_name}.",
                        code="over_return_quantity",
                        status_code=409,
                    )
                avail_map[orig_id] = avail_qty - qty

            if operation_kind == PosReturn.OP_DISCOUNT and raw_l.get("amount") is not None:
                l_total = _q2(raw_l.get("amount"))
                ratio = l_total / orig_line.total if orig_line.total > 0 else Decimal("0")
                l_net = _q2(orig_line.net_amount * ratio)
                l_tax = _q2(l_total - l_net)
            elif operation_kind == PosReturn.OP_DEBIT_INCREASE and raw_l.get("amount") is not None:
                l_total = _q2(raw_l.get("amount"))
                ratio = l_total / orig_line.total if orig_line.total > 0 else Decimal("1")
                l_net = _q2(orig_line.net_amount * ratio) if orig_line.total > 0 else l_total
                l_tax = _q2(l_total - l_net)
            else:
                ratio = qty / orig_line.quantity if orig_line.quantity > 0 else Decimal("0")
                l_net = _q2(orig_line.net_amount * ratio)
                l_tax = _q2(orig_line.tax_amount * ratio)
                l_total = _q2(orig_line.total * ratio)

            subtotal_net += l_net
            tax_total += l_tax
            grand_total += l_total
            built_lines.append(
                {
                    "original_line": orig_line,
                    "qty": qty,
                    "unit_price": orig_line.unit_price,
                    "net": l_net,
                    "tax": l_tax,
                    "total": l_total,
                    "position": idx,
                }
            )

        if not built_lines or grand_total <= Decimal("0.00"):
            raise PosError("El total de la devolución o nota debe ser mayor a cero.", code="empty_return")

        if note_kind == PosReturn.NOTE_CREDIT:
            avail_credit = Decimal(avail_info["available_credit_amount"])
            if grand_total > avail_credit + Decimal("0.05"):
                raise PosError(
                    f"El valor a acreditar ($ {grand_total:,.2f}) supera el saldo disponible de la venta ($ {avail_credit:,.2f}).",
                    code="over_return_amount",
                    status_code=409,
                )

        # Validar cupo
        quota_balance = invoicing_emission._active_balance(company)
        if not quota_balance or quota_balance.remaining_documents - quota_balance.committed_documents < 1:
            raise PosError("El cupo de documentos electrónicos está agotado o no vigente.", code="quota_exhausted", status_code=402)
        quota_balance.committed_documents += 1
        quota_balance.save(update_fields=["committed_documents", "updated_at"])

        # Validar reintegro financiero
        refund_status = PosReturn.REFUND_NONE
        refunded_total = Decimal("0.00")
        normalized_refunds = []
        if note_kind == PosReturn.NOTE_CREDIT:
            if confirm_refund_now and refunds_input:
                pm_ids = [str(r.get("payment_method_id") or "") for r in refunds_input if r.get("payment_method_id")]
                pm_map = {str(m.id): m for m in PosPaymentMethod.objects.filter(id__in=pm_ids, company=company, environment=company.environment, is_active=True)}
                cash_out_needed = Decimal("0.00")
                for r in refunds_input:
                    pm = pm_map.get(str(r.get("payment_method_id") or ""))
                    if not pm:
                        raise PosError("Medio de reintegro inválido o inactivo.", code="invalid_refund_method")
                    amt = _q2(r.get("amount") or 0)
                    if amt <= Decimal("0.00"):
                        raise PosError("Los montos de reintegro deben ser mayores a cero.", code="invalid_refund_amount")
                    ref = str(r.get("reference") or "").strip()[:120]
                    if pm.requires_reference and not ref:
                        raise PosError(f"Ingresa la referencia para el reintegro por {pm.name}.", code="reference_required")
                    if pm.affects_cash_drawer:
                        cash_out_needed += amt
                    refunded_total += amt
                    normalized_refunds.append({"pm": pm, "amount": amt, "reference": ref})

                if refunded_total > grand_total:
                    raise PosError("El reintegro supera el total de la devolución.", code="over_refund")
                if avail_info.get("is_credit_sale"):
                    max_paid_refund = Decimal(avail_info["max_refundable_amount"])
                    curr_debt = Decimal(avail_info["receivable_balance_due"])
                    excess_after_debt = max(Decimal("0.00"), grand_total - curr_debt)
                    allowed_refund = min(max_paid_refund, excess_after_debt)
                    if refunded_total > allowed_refund + Decimal("0.01"):
                        raise PosError(
                            f"En ventas a crédito o mixtas solo puedes reintegrar lo realmente pagado que exceda el saldo pendiente (máximo reintegrable: $ {allowed_refund:,.2f}). "
                            "El resto se descuenta del saldo en cartera.",
                            code="over_refund_paid",
                            status_code=409,
                        )
                if cash_out_needed > shift.expected_cash_amount:
                    raise PosError(
                        f"Efectivo insuficiente en el turno actual (disponible: $ {shift.expected_cash_amount:,.2f}).",
                        code="insufficient_cash",
                        status_code=409,
                    )
                if cash_out_needed > Decimal("0.00"):
                    shift.expected_cash_amount = shift.expected_cash_amount - cash_out_needed
                    shift.save(update_fields=["expected_cash_amount"])
                refund_status = PosReturn.REFUND_COMPLETED if refunded_total == grand_total else PosReturn.REFUND_PENDING
            else:
                refund_status = PosReturn.REFUND_PENDING

        pos_return = PosReturn.objects.create(
            company=company,
            environment=company.environment,
            return_number=_next_return_number(company),
            original_sale=sale,
            original_fiscal_number=sale.fiscal_number or sale.sale_number,
            original_cude=sale.cude,
            establishment=register.establishment,
            register=register,
            shift=shift,
            original_shift=sale.shift,
            cashier=user,
            operation_kind=operation_kind,
            note_kind=note_kind,
            reason_code=str(reason_code or ("1" if note_kind == PosReturn.NOTE_CREDIT else "9")),
            reason_label=str(reason_label or "")[:160],
            notes=str(notes or "")[:255],
            return_to_inventory=return_to_inventory,
            item_condition=item_condition,
            target_location=resolved_loc,
            document_uuid=uuid.uuid4(),
            commercial_status="confirmed",
            fiscal_status=PosSale.FISCAL_PROCESSING,
            refund_status=refund_status,
            inventory_status=PosReturn.INV_PENDING if return_to_inventory else PosReturn.INV_NONE,
            subtotal_net=_q2(subtotal_net),
            tax_total=_q2(tax_total),
            total=_q2(grand_total),
            refunded_total=_q2(refunded_total),
            quota_balance=quota_balance,
            quota_state="reserved",
            idempotency_key=idem_uuid,
            confirmed_at=timezone.now(),
        )

        for bl in built_lines:
            ol = bl["original_line"]
            PosReturnLine.objects.create(
                pos_return=pos_return,
                original_line=ol,
                product=ol.product,
                variant=ol.variant,
                product_name=ol.product_name,
                variant_sku=ol.variant_sku,
                unit_code=ol.unit_code,
                unit_name=ol.unit_name,
                quantity=bl["qty"],
                unit_price=bl["unit_price"],
                net_amount=bl["net"],
                tax_amount=bl["tax"],
                total=bl["total"],
                taxes_snapshot=ol.taxes_snapshot,
                position=bl["position"],
            )

        for idx, nr in enumerate(normalized_refunds):
            pm = nr["pm"]
            PosRefund.objects.create(
                company=company,
                environment=company.environment,
                pos_return=pos_return,
                register=register,
                shift=shift,
                cashier=user,
                payment_method=pm,
                payment_method_name=pm.name,
                category=pm.category,
                affects_cash_drawer=pm.affects_cash_drawer,
                amount=nr["amount"],
                reference=nr["reference"],
                status=PosRefund.STATUS_COMPLETED,
                idempotency_key=uuid.uuid5(idem_uuid, f"ref-{idx}"),
            )

        if sale.document_mode == "fev" and sale.sales_invoice_id:
            note_type = ElectronicNote.TYPE_CREDIT if note_kind == PosReturn.NOTE_CREDIT else ElectronicNote.TYPE_DEBIT
            adj_kind = (
                ElectronicNote.ADJUSTMENT_DEBIT_VALUE
                if note_type == ElectronicNote.TYPE_DEBIT
                else ElectronicNote.ADJUSTMENT_FULL_CANCELLATION
                if operation_kind == PosReturn.OP_VOID
                else ElectronicNote.ADJUSTMENT_DISCOUNT
                if operation_kind == PosReturn.OP_DISCOUNT
                else ElectronicNote.ADJUSTMENT_RETURN
            )
            note_lines_payload = [
                {
                    "product_id": bl["original_line"].product_id,
                    "variant_id": bl["original_line"].variant_id,
                    "product_name": bl["original_line"].product_name,
                    "variant_sku": bl["original_line"].variant_sku,
                    "unit_code": bl["original_line"].unit_code,
                    "unit_name": bl["original_line"].unit_name,
                    "quantity": str(bl["qty"]),
                    "unit_price": str(bl["unit_price"]),
                    "price_includes_tax": False,
                    "taxes": bl["original_line"].taxes_snapshot or [],
                }
                for bl in built_lines
            ]
            e_note = invoicing_notes.save_note_draft(
                company=company,
                invoice=sale.sales_invoice,
                actor=user,
                data={
                    "note_type": note_type,
                    "correction_code": pos_return.reason_code,
                    "correction_name": pos_return.reason_label,
                    "adjustment_kind": adj_kind,
                    "notes": pos_return.notes or pos_return.reason_label,
                    "physical_return": False,
                    "lines": note_lines_payload,
                },
            )
            if resolved_fev_note_res is None:
                resolved_fev_note_res = (
                    {"resolution_number": "18760000001", "prefix": "NC" if note_type == ElectronicNote.TYPE_CREDIT else "ND"}
                    if simulate
                    else invoicing_notes.resolve_note_resolution(company, note_type)
                )
            if not simulate and not resolved_fev_note_res.get("resolution_number"):
                label = "Nota Crédito electrónica (NCFE)" if note_type == ElectronicNote.TYPE_CREDIT else "Nota Débito electrónica (NDFE)"
                raise PosError(
                    f"No existe una resolución fiscal activa para {label} en esta empresa y ambiente ({company.environment}).",
                    code="note_resolution_missing",
                    status_code=409,
                )
            e_note.client_uuid = pos_return.document_uuid
            e_note.prefix = str(resolved_fev_note_res.get("prefix") or "").strip()
            e_note.quota_state = ElectronicNote.QUOTA_RESERVED
            e_note.save(update_fields=["client_uuid", "prefix", "quota_state", "updated_at"])
            pos_return.electronic_note = e_note
            pos_return.save(update_fields=["electronic_note"])

            e_payload = invoicing_notes.build_note_matias_payload(
                e_note,
                idempotency_key=str(pos_return.document_uuid),
                resolution_number=str(resolved_fev_note_res.get("resolution_number") or ""),
            )
            e_att = ElectronicNoteEmissionAttempt.objects.create(
                note=e_note,
                company=company,
                environment=company.environment,
                created_by=user,
                attempt_number=1,
                idempotency_key=pos_return.document_uuid,
                status=ElectronicNoteEmissionAttempt.STATUS_QUEUED,
                request_payload=e_payload,
                simulated=simulate,
            )
            fev_note_attempt_id = e_att.pk
        else:
            if resolved_pos_note_res is None:
                resolved_pos_note_res = resolve_active_pos_note_resolution(company, company.environment, note_kind)
            if not simulate and not resolved_pos_note_res.get("resolution_number"):
                raise _pos_note_resolution_missing_error(note_kind, company.environment)
            payload = build_pos_note_payload(pos_return, resolved_resolution=resolved_pos_note_res)
            att = PosReturnFiscalAttempt.objects.create(
                company=company,
                environment=company.environment,
                pos_return=pos_return,
                note_kind=note_kind,
                attempt_number=1,
                document_uuid=pos_return.document_uuid,
                status=PosFiscalEmissionAttempt.STATUS_QUEUED,
                payload=payload,
                simulated=simulate,
                simulation_scenario=simulation_scenario,
                created_by=user,
            )
            attempt_id = att.pk

        PosSaleAudit.objects.create(
            sale=sale,
            actor=user,
            action="pos.return_created",
            details={"return_number": pos_return.return_number, "total": str(pos_return.total), "note_kind": note_kind},
        )
        AuditLog.objects.create(
            actor=user,
            tenant=company.tenant,
            action="pos.return_confirmed",
            entity="PosReturn",
            status="info",
            message=f"Devolución/Nota POS {pos_return.return_number} sobre {sale.sale_number} por $ {pos_return.total:,.2f}.",
            metadata={"pos_return_id": str(pos_return.id), "sale_id": str(sale.id)},
        )

    # Transmisión fuera de la transacción atómica
    if fev_note_attempt_id is not None:
        invoicing_notes_emission.process_note_attempt(fev_note_attempt_id, actor=user)
        _sync_return_from_electronic_note(pos_return.id, actor=user)
    elif attempt_id is not None:
        process_pos_return_fiscal_attempt(attempt_id, actor=user)

    pos_return = PosReturn.objects.prefetch_related("lines", "refunds", "fiscal_attempts").get(id=pos_return.id)
    return {"pos_return": pos_return, "idempotent_replay": False}


def _sync_return_from_electronic_note(return_id, actor=None) -> PosReturn:
    ret = PosReturn.objects.select_related("electronic_note").get(id=return_id)
    note = ret.electronic_note
    if not note:
        return ret
    st_map = {
        ElectronicNote.STATUS_VALIDATED: PosSale.FISCAL_ACCEPTED,
        ElectronicNote.STATUS_REJECTED: PosSale.FISCAL_REJECTED,
        ElectronicNote.STATUS_UNCERTAIN: PosSale.FISCAL_UNCERTAIN,
    }
    ret.fiscal_status = st_map.get(note.status, PosSale.FISCAL_PROCESSING)
    ret.fiscal_number = note.fiscal_number or ret.fiscal_number
    ret.cude = note.cude or ret.cude
    ret.last_fiscal_error = note.last_error or ""
    ret.quota_state = note.quota_state or ret.quota_state
    update_fields = [
        "fiscal_status",
        "fiscal_number",
        "cude",
        "last_fiscal_error",
        "quota_state",
        "fiscal_validated_at",
        "updated_at",
    ]
    if note.status == ElectronicNote.STATUS_VALIDATED and not ret.fiscal_validated_at:
        ret.fiscal_validated_at = note.validated_at or timezone.now()
    if (
        ret.fiscal_status == PosSale.FISCAL_ACCEPTED
        and ret.note_kind == PosReturn.NOTE_CREDIT
        and ret.refund_status == PosReturn.REFUND_PENDING
        and (ret.refunded_total or Decimal("0.00")) <= Decimal("0.00")
    ):
        from apps.receivables.models import ReceivableAdjustment

        adj = ReceivableAdjustment.objects.select_related("account").filter(source_key=f"note:{note.id}").first()
        if (
            adj
            and (adj.amount or Decimal("0.00")) >= (ret.total or Decimal("0.00"))
            and (adj.account.credit_balance or Decimal("0.00")) <= Decimal("0.00")
        ):
            ret.refund_status = PosReturn.REFUND_NONE
            update_fields.append("refund_status")
    ret.save(update_fields=update_fields)
    if ret.fiscal_status == PosSale.FISCAL_ACCEPTED and ret.return_to_inventory:
        confirm_pos_return_inventory(ret, actor=actor)
    return PosReturn.objects.get(id=ret.id)


def _simulated_pos_note_response(attempt: PosReturnFiscalAttempt) -> dict[str, Any]:
    scenario = attempt.simulation_scenario or "success"
    if scenario == "timeout":
        return {"ok": False, "status_code": 0, "error_type": "TIMEOUT", "data": {}, "error": "Timeout simulado nota POS."}
    if scenario == "rejected":
        return {
            "ok": False,
            "status_code": 422,
            "error_type": "HTTP_422",
            "data": {"error_code": "DIAN_NOTE_REJECTED", "message": "Rechazo simulado en nota POS."},
            "error": "Rechazo simulado.",
        }
    prefix = "NCPOS" if attempt.note_kind == PosReturn.NOTE_CREDIT else "NDPOS"
    return {
        "ok": True,
        "status_code": 200,
        "data": {
            "uuid": str(uuid.uuid4()),
            "document_number": f"{prefix}{attempt.attempt_number:04d}",
            "XmlDocumentKey": uuid.uuid4().hex + uuid.uuid4().hex[:32],
            "qr": {"qrDian": "https://catalogo-vpfe-hab.dian.gov.co/document/searchqr"},
            "response": {"IsValid": "true", "StatusCode": "00", "StatusMessage": "Nota POS simulada aceptada."},
        },
    }


def _apply_return_accepted(ret: PosReturn, attempt: PosReturnFiscalAttempt, extracted: dict[str, Any], actor=None):
    data = extracted.get("raw") or {}
    fiscal = extracted.get("fiscal") or {}
    qr = data.get("qr") if isinstance(data.get("qr"), dict) else {}
    cude = extracted.get("cufe") or str(data.get("XmlDocumentKey") or "")
    fiscal_number = extracted.get("fiscal_number") or ret.fiscal_number or ret.return_number
    now = timezone.now()

    PosReturnFiscalAttempt.objects.filter(pk=attempt.pk).update(
        status=PosFiscalEmissionAttempt.STATUS_VALIDATED,
        provider_code=str(fiscal.get("StatusCode") or "00"),
        message=str(fiscal.get("StatusMessage") or "Nota POS validada."),
        response_data=data,
        updated_at=now,
    )
    PosReturn.objects.filter(id=ret.id).update(
        fiscal_status=PosSale.FISCAL_ACCEPTED,
        fiscal_number=fiscal_number[:40],
        cude=cude[:128],
        qr_url=str(qr.get("qrDian") or ""),
        last_fiscal_error="",
        fiscal_validated_at=now,
        updated_at=now,
    )
    _consume_return_quota(ret)
    if ret.return_to_inventory:
        confirm_pos_return_inventory(ret, actor=actor)
    try:
        from apps.receivables.services import apply_pos_return_to_receivable

        apply_pos_return_to_receivable(PosReturn.objects.get(pk=ret.pk), actor=actor)
    except Exception as exc:
        from apps.receivables.models import ReceivableSyncIssue
        from apps.receivables.services import record_receivable_sync_issue

        record_receivable_sync_issue(
            company=ret.company,
            event_type=ReceivableSyncIssue.EVENT_POS_RETURN,
            source_key=f"pos_return:{ret.id}",
            source_id=str(ret.id),
            source_number=ret.fiscal_number or ret.return_number,
            error=exc,
        )


def process_pos_return_fiscal_attempt(attempt_id, actor=None) -> PosReturnFiscalAttempt:
    attempt = PosReturnFiscalAttempt.objects.select_related("pos_return", "company").get(pk=attempt_id)
    ret = attempt.pos_return
    if attempt.status in {PosFiscalEmissionAttempt.STATUS_VALIDATED, PosFiscalEmissionAttempt.STATUS_REJECTED}:
        return attempt
    if ret.fiscal_status == PosSale.FISCAL_ACCEPTED:
        return attempt

    claimed = PosReturnFiscalAttempt.objects.filter(pk=attempt.pk, status=PosFiscalEmissionAttempt.STATUS_QUEUED).update(
        status=PosFiscalEmissionAttempt.STATUS_SENDING,
        updated_at=timezone.now(),
    )
    if not claimed:
        return PosReturnFiscalAttempt.objects.get(pk=attempt.pk)

    if attempt.simulated:
        response = _simulated_pos_note_response(attempt)
    else:
        if not invoicing_emission.emission_enabled_for(attempt.company):
            PosReturnFiscalAttempt.objects.filter(pk=attempt.pk).update(
                status=PosFiscalEmissionAttempt.STATUS_FAILED,
                message="Emisión nota POS bloqueada por el gate fiscal/UBL.",
                updated_at=timezone.now(),
            )
            PosReturn.objects.filter(id=ret.id).update(
                fiscal_status=PosSale.FISCAL_REJECTED,
                last_fiscal_error="Emisión nota POS bloqueada por el gate fiscal/UBL.",
                updated_at=timezone.now(),
            )
            return PosReturnFiscalAttempt.objects.get(pk=attempt.pk)

        try:
            connection, link = invoicing_emission._connection(attempt.company)
            token = decrypt_secret(connection.encrypted_access_token)
        except Exception:
            PosReturnFiscalAttempt.objects.filter(pk=attempt.pk).update(
                status=PosFiscalEmissionAttempt.STATUS_UNCERTAIN,
                message="No se pudo preparar la conexión con el proveedor fiscal.",
                updated_at=timezone.now(),
            )
            PosReturn.objects.filter(id=ret.id).update(fiscal_status=PosSale.FISCAL_UNCERTAIN, updated_at=timezone.now())
            return PosReturnFiscalAttempt.objects.get(pk=attempt.pk)

        query = urlencode({"client_uuid": link.matias_client_uuid})
        base_route = "/auto-increment/credit-notes" if attempt.note_kind == PosReturn.NOTE_CREDIT else "/auto-increment/debit-notes"
        prior_uuid = (
            ret.fiscal_attempts.filter(status=PosFiscalEmissionAttempt.STATUS_REJECTED)
            .exclude(matias_uuid="")
            .order_by("-attempt_number")
            .values_list("matias_uuid", flat=True)
            .first()
            or ""
        )
        endpoint = f"{base_route}/{prior_uuid}?{query}" if prior_uuid else f"{base_route}?{query}"
        method = "PATCH" if prior_uuid else "POST"
        try:
            response = matias_request(connection, endpoint, method=method, token=token, payload=attempt.payload, timeout=25)
        except Exception:
            response = {"ok": False, "status_code": 0, "error_type": "EXCEPTION", "data": {}, "error": "Fallo de comunicación con el proveedor fiscal."}

    classification, code, extracted = classify_matias_response(response)
    data = extracted["raw"]
    remote_uuid = extracted["shipping_history_uuid"] or str(data.get("uuid") or "")
    PosReturnFiscalAttempt.objects.filter(pk=attempt.pk).update(
        http_status=response.get("status_code"),
        provider_code=code,
        matias_uuid=remote_uuid[:64],
        zip_key=extracted["zip_key"][:120],
        response_data=data,
        updated_at=timezone.now(),
    )

    if classification == "accepted":
        _apply_return_accepted(ret, attempt, extracted, actor=actor)
    elif classification == "rejected":
        msg = extract_matias_error_message(extracted, response=response, default="Nota POS rechazada por el proveedor fiscal / DIAN.")
        PosReturnFiscalAttempt.objects.filter(pk=attempt.pk).update(status=PosFiscalEmissionAttempt.STATUS_REJECTED, message=msg)
        PosReturn.objects.filter(id=ret.id).update(fiscal_status=PosSale.FISCAL_REJECTED, last_fiscal_error=msg)
        _release_pos_return_quota(ret)
    else:
        msg = extract_matias_error_message(extracted, response=response, default="Respuesta incierta en nota POS; pendiente de conciliación.")
        PosReturnFiscalAttempt.objects.filter(pk=attempt.pk).update(status=PosFiscalEmissionAttempt.STATUS_UNCERTAIN, message=msg)
        PosReturn.objects.filter(id=ret.id).update(fiscal_status=PosSale.FISCAL_UNCERTAIN, last_fiscal_error=msg)

    return PosReturnFiscalAttempt.objects.get(pk=attempt.pk)


def retry_or_reconcile_pos_return_fiscal(
    *,
    company: Company,
    return_id: str,
    user,
    simulate: bool = False,
    simulation_scenario: str = "success",
) -> PosReturn:
    ret = PosReturn.objects.select_related("electronic_note").filter(id=return_id, company=company, environment=company.environment).first()
    if not ret:
        raise PosError("Devolución POS no encontrada.", code="return_not_found", status_code=404)
    if ret.fiscal_status == PosSale.FISCAL_ACCEPTED:
        return ret

    if ret.electronic_note_id:
        note = ret.electronic_note
        last_e = note.emission_attempts.order_by("-attempt_number").first()
        can_retry_fev = False
        released_from_uncertain_fev = False
        check: dict[str, Any] = {}
        if ret.fiscal_status == PosSale.FISCAL_UNCERTAIN and last_e:
            check = invoicing_notes_emission.check_note_absent_upstream(note, last_e)
            state = check["state"]
            if state in ("accepted", "rejected", "uncertain"):
                return _sync_return_from_electronic_note(ret.id, actor=user)
            # Ausencia confirmada en el proveedor fiscal: permitir reintento seguro con resolución vigente
            can_retry_fev = True
            released_from_uncertain_fev = True
        elif last_e and last_e.status in (
            ElectronicNoteEmissionAttempt.STATUS_REJECTED,
            ElectronicNoteEmissionAttempt.STATUS_FAILED,
        ):
            can_retry_fev = True

        if can_retry_fev and last_e:
            if simulate:
                res_cfg = {
                    "resolution_number": "18760000001",
                    "prefix": "NC" if note.note_type == ElectronicNote.TYPE_CREDIT else "ND",
                }
            else:
                res_cfg = invoicing_notes.resolve_note_resolution(company, note.note_type)
                if not res_cfg.get("resolution_number"):
                    label = (
                        "Nota Crédito electrónica (NCFE)"
                        if note.note_type == ElectronicNote.TYPE_CREDIT
                        else "Nota Débito electrónica (NDFE)"
                    )
                    raise PosError(
                        f"No existe una resolución fiscal activa para {label} en esta empresa y ambiente ({ret.environment}). "
                        "Configura o sincroniza la resolución de notas electrónicas antes de reintentar.",
                        code="note_resolution_missing",
                        status_code=409,
                    )

            if released_from_uncertain_fev:
                new_uuid = uuid.uuid4()
                invoicing_notes_emission.release_note_quota(note)
                ElectronicNoteEmissionAttempt.objects.filter(pk=last_e.pk).update(
                    status=ElectronicNoteEmissionAttempt.STATUS_FAILED,
                    message=(
                        f"{check.get('message', 'No existe en proveedor fiscal.')} Liberada para reintento seguro con UUID {new_uuid}."
                    )[:500],
                    updated_at=timezone.now(),
                )
                note.client_uuid = new_uuid
                note.matias_uuid = ""
                note.status = ElectronicNote.STATUS_REJECTED
                note.last_error = ""
                note.rejection_reason = ""
                note.prefix = str(res_cfg.get("prefix") or note.prefix or "").strip()
                note.save(
                    update_fields=[
                        "client_uuid",
                        "matias_uuid",
                        "status",
                        "last_error",
                        "rejection_reason",
                        "prefix",
                        "updated_at",
                    ]
                )
                PosReturn.objects.filter(id=ret.id).update(
                    document_uuid=new_uuid,
                    fiscal_status=PosSale.FISCAL_PENDING,
                    last_fiscal_error="",
                )
                ret.refresh_from_db()
            elif not note.prefix and res_cfg.get("prefix"):
                note.prefix = str(res_cfg.get("prefix") or "").strip()
                note.save(update_fields=["prefix", "updated_at"])

            # Reservar cupo únicamente si no está reservado, manteniendo el mismo ElectronicNote
            locked_note = invoicing_notes_emission.reserve_note_quota(note)
            if not locked_note.prefix and res_cfg.get("prefix"):
                locked_note.prefix = str(res_cfg.get("prefix") or "").strip()
                locked_note.save(update_fields=["prefix", "updated_at"])
            preserved_uuid = str(locked_note.client_uuid or ret.document_uuid)
            rebuilt_payload = invoicing_notes.build_note_matias_payload(
                locked_note,
                idempotency_key=preserved_uuid,
                resolution_number=str(res_cfg.get("resolution_number") or ""),
            )
            new_e = ElectronicNoteEmissionAttempt.objects.create(
                note=locked_note,
                company=company,
                environment=company.environment,
                created_by=user,
                attempt_number=last_e.attempt_number + 1,
                idempotency_key=uuid.uuid4(),
                status=ElectronicNoteEmissionAttempt.STATUS_QUEUED,
                request_payload=rebuilt_payload,
                simulated=simulate,
            )
            invoicing_notes_emission.process_note_attempt(new_e.pk, actor=user)
            return _sync_return_from_electronic_note(ret.id, actor=user)
        return _sync_return_from_electronic_note(ret.id, actor=user)

    last_att = ret.fiscal_attempts.order_by("-attempt_number").first()
    if not last_att:
        raise PosError("No hay intento fiscal previo.", code="attempt_not_found", status_code=404)

    released_from_uncertain = False
    if ret.fiscal_status == PosSale.FISCAL_UNCERTAIN:
        if last_att.simulated:
            res = _simulated_pos_note_response(
                PosReturnFiscalAttempt(
                    attempt_number=last_att.attempt_number, note_kind=ret.note_kind, simulation_scenario=simulation_scenario
                )
            )
            classification, _, extracted = classify_matias_response(res)
            if classification == "accepted":
                _apply_return_accepted(ret, last_att, extracted, actor=user)
            return PosReturn.objects.prefetch_related("lines", "refunds", "fiscal_attempts").get(id=ret.id)
        else:
            from apps.invoicing.emission import _response_confirms_not_found

            connection, link = invoicing_emission._connection(company)
            token = decrypt_secret(connection.encrypted_access_token)
            lookups: list[str] = []
            for cand in (last_att.matias_uuid, str(last_att.document_uuid or ""), str(ret.document_uuid or "")):
                c = str(cand or "").strip()
                if c and c not in lookups:
                    lookups.append(c)
            primary_lookup = lookups[0] if lookups else ""
            res = query_matias_status(
                connection,
                token=token,
                client_uuid=link.matias_client_uuid,
                lookup_uuid=primary_lookup,
                zip_key=last_att.zip_key,
            )
            classification = res.get("classification")
            code = str(res.get("code") or "")
            extracted = res.get("extracted") or {}
            if classification == "accepted":
                _apply_return_accepted(ret, last_att, extracted, actor=user)
                return PosReturn.objects.prefetch_related("lines", "refunds", "fiscal_attempts").get(id=ret.id)
            if classification == "rejected":
                msg = extract_matias_error_message(extracted, default="Rechazado en conciliación.")
                PosReturnFiscalAttempt.objects.filter(pk=last_att.pk).update(status=PosFiscalEmissionAttempt.STATUS_REJECTED, provider_code=code, message=msg)
                PosReturn.objects.filter(id=ret.id).update(fiscal_status=PosSale.FISCAL_REJECTED, last_fiscal_error=msg)
                _release_pos_return_quota(ret)
                return PosReturn.objects.prefetch_related("lines", "refunds", "fiscal_attempts").get(id=ret.id)

            # Confirmar ausencia explícita en TODOS los identificadores antes de liberar para reintento seguro
            raw_resp = res.get("response") or {}
            used_uuid_lookup = not bool(last_att.zip_key)
            all_absent = _response_confirms_not_found(raw_resp, used_uuid_lookup=used_uuid_lookup)
            if all_absent:
                for extra_uuid in lookups[1:]:
                    extra_res = query_matias_status(
                        connection,
                        token=token,
                        client_uuid=link.matias_client_uuid,
                        lookup_uuid=extra_uuid,
                    )
                    if extra_res.get("classification") == "accepted":
                        _apply_return_accepted(ret, last_att, extra_res.get("extracted") or {}, actor=user)
                        return PosReturn.objects.prefetch_related("lines", "refunds", "fiscal_attempts").get(id=ret.id)
                    if extra_res.get("classification") == "rejected":
                        msg = extract_matias_error_message(extra_res.get("extracted") or {}, default="Rechazado en conciliación.")
                        PosReturnFiscalAttempt.objects.filter(pk=last_att.pk).update(
                            status=PosFiscalEmissionAttempt.STATUS_REJECTED,
                            provider_code=str(extra_res.get("code") or ""),
                            message=msg,
                        )
                        PosReturn.objects.filter(id=ret.id).update(fiscal_status=PosSale.FISCAL_REJECTED, last_fiscal_error=msg)
                        _release_pos_return_quota(ret)
                        return PosReturn.objects.prefetch_related("lines", "refunds", "fiscal_attempts").get(id=ret.id)
                    if not _response_confirms_not_found(extra_res.get("response"), used_uuid_lookup=True):
                        all_absent = False
                        break

            if not all_absent:
                # Respuesta ambigua / 5xx / timeout: mantener UNCERTAIN (fail-closed, no reemitir)
                return PosReturn.objects.prefetch_related("lines", "refunds", "fiscal_attempts").get(id=ret.id)

            # Validar resolución NCPE/NDPE ANTES de rotar UUID o alterar el estado del intento previo.
            resolved_res = resolve_active_pos_note_resolution(company, ret.environment, ret.note_kind)
            if not simulate and not resolved_res.get("resolution_number"):
                raise _pos_note_resolution_missing_error(ret.note_kind, ret.environment, for_retry=True)

            # Ausencia confirmada: rotar UUID y permitir reintento con resolución vigente sin tocar reintegro ni venta
            new_uuid = uuid.uuid4()
            PosReturnFiscalAttempt.objects.filter(pk=last_att.pk).update(
                status=PosFiscalEmissionAttempt.STATUS_FAILED,
                message=(
                    f"Verificado en proveedor por UUID ({', '.join(lookups)}): no existe. "
                    f"Liberada para reintento seguro con UUID {new_uuid}."
                )[:1000],
                updated_at=timezone.now(),
            )
            PosReturn.objects.filter(id=ret.id).update(
                document_uuid=new_uuid,
                fiscal_status=PosSale.FISCAL_REJECTED,
                last_fiscal_error="",
            )
            ret.refresh_from_db()
            released_from_uncertain = True
    else:
        resolved_res = resolve_active_pos_note_resolution(company, ret.environment, ret.note_kind)
        if not simulate and not resolved_res.get("resolution_number"):
            raise _pos_note_resolution_missing_error(ret.note_kind, ret.environment, for_retry=True)

    rebuilt_payload = build_pos_note_payload(ret, resolved_resolution=resolved_res)

    new_att = PosReturnFiscalAttempt.objects.create(
        company=company,
        environment=company.environment,
        pos_return=ret,
        note_kind=ret.note_kind,
        attempt_number=last_att.attempt_number + 1,
        document_uuid=ret.document_uuid,
        status=PosFiscalEmissionAttempt.STATUS_QUEUED,
        payload=rebuilt_payload,
        simulated=simulate,
        simulation_scenario=simulation_scenario,
        created_by=user,
    )
    if released_from_uncertain:
        PosReturn.objects.filter(id=ret.id).update(fiscal_status=PosSale.FISCAL_PENDING)
    process_pos_return_fiscal_attempt(new_att.pk, actor=user)
    return PosReturn.objects.prefetch_related("lines", "refunds", "fiscal_attempts").get(id=ret.id)
