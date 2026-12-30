from __future__ import annotations

import logging
import uuid
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from urllib.parse import urlencode

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.billing.models import SubscriptionModuleBalance
from apps.companies.models import Company
from apps.dian.fiscal_engine import classify_matias_response, extract_matias_error_message, query_matias_status
from apps.dian.matias_service import decrypt_secret, matias_request
from apps.inventory import stock_services
from apps.inventory.models import ProductVariant, StockBalance, StockMovement
from apps.invoicing import emission as invoicing_emission
from apps.invoicing import fiscal as invoicing_fiscal
from apps.invoicing.models import (
    InvoiceEmissionAttempt,
    InvoiceFiscalPreparation,
    SalesInvoice,
    SalesInvoiceLine,
    SalesInvoiceLineTax,
    SalesInvoicePayment,
    StockReservation,
)

from .models import (
    PosCheckoutAttempt,
    PosConfig,
    PosFiscalEmissionAttempt,
    PosPaymentMethod,
    PosRegister,
    PosSale,
    PosSaleAudit,
    PosSalePayment,
    PosShift,
)
from .sales_services import save_or_suspend_pos_sale
from .services import PosError, get_or_create_pos_config

logger = logging.getLogger(__name__)

DEFAULT_POS_PAYMENT_METHODS = [
    {
        "code": "CASH",
        "name": "Efectivo",
        "category": PosPaymentMethod.CATEGORY_CASH,
        "payment_method_id": 1,
        "means_payment_id": 10,
        "means_payment_name": "Efectivo",
        "affects_cash_drawer": True,
        "requires_reference": False,
        "sort_order": 1,
    },
    {
        "code": "DEBIT_CARD",
        "name": "Tarjeta débito",
        "category": PosPaymentMethod.CATEGORY_CARD,
        "payment_method_id": 1,
        "means_payment_id": 49,
        "means_payment_name": "Tarjeta Débito",
        "affects_cash_drawer": False,
        "requires_reference": True,
        "sort_order": 2,
    },
    {
        "code": "CREDIT_CARD",
        "name": "Tarjeta crédito",
        "category": PosPaymentMethod.CATEGORY_CARD,
        "payment_method_id": 1,
        "means_payment_id": 48,
        "means_payment_name": "Tarjeta Crédito",
        "affects_cash_drawer": False,
        "requires_reference": True,
        "sort_order": 3,
    },
    {
        "code": "TRANSFER",
        "name": "Transferencia bancaria",
        "category": PosPaymentMethod.CATEGORY_TRANSFER,
        "payment_method_id": 1,
        "means_payment_id": 47,
        "means_payment_name": "Transferencia Débito Bancaria",
        "affects_cash_drawer": False,
        "requires_reference": True,
        "sort_order": 4,
    },
    {
        "code": "NEQUI",
        "name": "Nequi",
        "category": PosPaymentMethod.CATEGORY_TRANSFER,
        "payment_method_id": 1,
        "means_payment_id": 47,
        "means_payment_name": "Transferencia Débito Bancaria",
        "affects_cash_drawer": False,
        "requires_reference": True,
        "sort_order": 5,
    },
    {
        "code": "DAVIPLATA",
        "name": "Daviplata",
        "category": PosPaymentMethod.CATEGORY_TRANSFER,
        "payment_method_id": 1,
        "means_payment_name": "Transferencia Débito Bancaria",
        "means_payment_id": 47,
        "affects_cash_drawer": False,
        "requires_reference": True,
        "sort_order": 6,
    },
]


def _q2(value: Decimal | str | int | float) -> Decimal:
    return Decimal(str(value or "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def ensure_default_pos_payment_methods(company: Company) -> list[PosPaymentMethod]:
    existing = list(
        PosPaymentMethod.objects.filter(company=company, environment=company.environment).order_by("sort_order", "name")
    )
    if existing:
        return existing
    created = []
    for item in DEFAULT_POS_PAYMENT_METHODS:
        obj, _ = PosPaymentMethod.objects.get_or_create(
            company=company,
            environment=company.environment,
            code=item["code"],
            defaults={
                "name": item["name"],
                "category": item["category"],
                "fiscal_payment_method_id": item["payment_method_id"],
                "means_payment_id": item["means_payment_id"],
                "means_payment_name": item["means_payment_name"],
                "affects_cash_drawer": item["affects_cash_drawer"],
                "requires_reference": item["requires_reference"],
                "is_active": True,
                "sort_order": item["sort_order"],
            },
        )
        created.append(obj)
    return created


def save_pos_payment_method(
    *,
    company: Company,
    data: dict[str, Any],
    method_id: str | None = None,
) -> PosPaymentMethod:
    ensure_default_pos_payment_methods(company)
    name = str(data.get("name") or "").strip()
    code = str(data.get("code") or "").strip().upper()
    if not name:
        raise PosError("El nombre del medio de pago es obligatorio.", code="name_required")
    if not code:
        raise PosError("El código interno del medio de pago es obligatorio.", code="code_required")
    try:
        means_payment_id = int(data.get("means_payment_id") or 10)
    except (TypeError, ValueError):
        raise PosError("El medio de pago seleccionado es inválido.", code="invalid_means_payment")
    if means_payment_id <= 0:
        raise PosError("El medio de pago seleccionado es inválido.", code="invalid_means_payment")

    try:
        fiscal_method = int(data.get("payment_method_id") or 1)
    except (TypeError, ValueError):
        fiscal_method = 1
    if fiscal_method != 1:
        raise PosError(
            "El crédito se activa directamente en el cobro de la venta POS (emite Factura Electrónica y registra el saldo en Cartera); no crees un medio de caja ficticio para crédito.",
            code="credit_reserved",
        )

    category = str(data.get("category") or PosPaymentMethod.CATEGORY_OTHER)
    valid_categories = {c[0] for c in PosPaymentMethod.CATEGORIES}
    if category not in valid_categories:
        category = PosPaymentMethod.CATEGORY_OTHER

    affects_cash = bool(data.get("affects_cash_drawer", category == PosPaymentMethod.CATEGORY_CASH))
    requires_ref = bool(data.get("requires_reference", False))
    is_active = bool(data.get("is_active", True))
    means_name = str(data.get("means_payment_name") or name).strip()[:120]
    sort_order = int(data.get("sort_order") or 10)

    if method_id:
        obj = PosPaymentMethod.objects.filter(id=method_id, company=company, environment=company.environment).first()
        if not obj:
            raise PosError("Medio de pago POS no encontrado.", code="payment_method_not_found", status_code=404)
        if PosPaymentMethod.objects.filter(company=company, environment=company.environment, code=code).exclude(id=obj.id).exists():
            raise PosError("Ya existe otro medio de pago con ese código.", code="duplicate_code")
        obj.name = name[:80]
        obj.code = code[:32]
        obj.category = category
        obj.fiscal_payment_method_id = fiscal_method
        obj.means_payment_id = means_payment_id
        obj.means_payment_name = means_name
        obj.affects_cash_drawer = affects_cash
        obj.requires_reference = requires_ref
        obj.is_active = is_active
        obj.sort_order = sort_order
        obj.save()
        return obj

    if PosPaymentMethod.objects.filter(company=company, environment=company.environment, code=code).exists():
        raise PosError("Ya existe un medio de pago con ese código.", code="duplicate_code")

    return PosPaymentMethod.objects.create(
        company=company,
        environment=company.environment,
        name=name[:80],
        code=code[:32],
        category=category,
        fiscal_payment_method_id=fiscal_method,
        means_payment_id=means_payment_id,
        means_payment_name=means_name,
        affects_cash_drawer=affects_cash,
        requires_reference=requires_ref,
        is_active=is_active,
        sort_order=sort_order,
    )


def _next_pos_sale_number(company: Company, register: PosRegister) -> str:
    prefix = (register.sales_code_prefix or "POS").strip().upper() or "POS"
    count = (
        PosSale.objects.filter(company=company, environment=company.environment)
        .exclude(sale_number="")
        .count()
    )
    candidate_num = count + 1
    while True:
        code = f"{prefix}-{candidate_num:06d}"
        if not PosSale.objects.filter(company=company, environment=company.environment, sale_number=code).exists():
            return code
        candidate_num += 1


def _build_pos_lines_and_taxes(sale: PosSale) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    matias_lines = []
    tax_groups: dict[tuple[str, str], dict[str, Decimal | str]] = {}
    for line in sale.lines.prefetch_related("taxes").all():
        qty_str = f"{line.quantity:.3f}".rstrip("0").rstrip(".") or "1"
        unit_id = "70"
        if line.product_id and line.product and line.product.unit_id and line.product.unit.matias_unit_id:
            unit_id = str(line.product.unit.matias_unit_id)

        line_tax_totals = []
        for t in line.taxes.all():
            line_tax_totals.append(
                {
                    "tax_id": str(t.tax_id),
                    "tax_amount": float(_q2(t.amount)),
                    "taxable_amount": float(_q2(t.taxable_base)),
                    "percent": float(t.rate),
                }
            )
            key = (str(t.tax_id), f"{t.rate:.4f}")
            bucket = tax_groups.setdefault(
                key,
                {
                    "tax_id": str(t.tax_id),
                    "tax_amount": Decimal("0.00"),
                    "taxable_amount": Decimal("0.00"),
                    "percent": float(t.rate),
                },
            )
            bucket["tax_amount"] = Decimal(bucket["tax_amount"]) + _q2(t.amount)
            bucket["taxable_amount"] = Decimal(bucket["taxable_amount"]) + _q2(t.taxable_base)

        net_unit = line.net_amount / line.quantity if line.quantity > 0 else line.unit_price
        line_payload = {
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
            line_payload["tax_totals"] = line_tax_totals
        matias_lines.append(line_payload)

    agg_taxes = [
        {
            "tax_id": b["tax_id"],
            "tax_amount": float(_q2(b["tax_amount"])),
            "taxable_amount": float(_q2(b["taxable_amount"])),
            "percent": b["percent"],
        }
        for b in tax_groups.values()
    ]
    return matias_lines, agg_taxes


def _resolve_numbering_snapshot(company: Company, environment: str, type_document_id: int) -> tuple[str, str]:
    """Obtiene resolución y prefijo activos desde NumberingRangeSnapshot o MATIAS /resolutions."""
    from apps.invoicing.models import NumberingRangeSnapshot

    snaps = NumberingRangeSnapshot.objects.filter(
        company=company,
        environment=environment,
        kind=NumberingRangeSnapshot.KIND_RESOLUTIONS,
        success=True,
    ).order_by("-fetched_at")
    for snap in snaps:
        resolutions = (snap.payload or {}).get("resolutions") or []
        for item in resolutions:
            if not isinstance(item, dict):
                continue
            td = item.get("type_document_id") or item.get("document_type_id")
            if td is not None and int(td) != int(type_document_id):
                continue
            if item.get("active") is False or item.get("is_active") is False:
                continue
            res_num = str(item.get("resolution_number") or "").strip()
            pref = str(item.get("prefix") or "").strip()
            if res_num:
                return res_num, pref

    if int(type_document_id) == invoicing_fiscal.DOCUMENT_TYPE_INVOICE:
        try:
            data = invoicing_fiscal.fetch_numbering_ranges(company, sync=False)
            for item in data.get("resolutions") or []:
                if isinstance(item, dict) and item.get("active", True) and item.get("resolution_number"):
                    return str(item["resolution_number"]).strip(), str(item.get("prefix") or "").strip()
        except Exception:
            pass
    return "", ""


def resolve_active_pos_resolution(
    company: Company,
    register: PosRegister | None,
    pos_config: PosConfig,
    document_mode: str,
) -> tuple[str, str]:
    """Resuelve centralmente la resolución y prefijo activos para POS (20) o FEV (7)."""
    if document_mode == PosConfig.DOC_MODE_FEV:
        snap_res, snap_pref = _resolve_numbering_snapshot(company, company.environment, 7)
        res_num = (pos_config.fev_resolution_number or (register.resolution_number if register else "") or snap_res or "").strip()
        pref = (pos_config.fev_prefix or (register.prefix if register else "") or snap_pref or "").strip()
        return res_num, pref
    snap_res, snap_pref = _resolve_numbering_snapshot(company, company.environment, 20)
    res_num = ((register.resolution_number if register else "") or pos_config.pos_resolution_number or snap_res or "").strip()
    pref = ((register.prefix if register else "") or pos_config.pos_prefix or snap_pref or "").strip()
    return res_num, pref


def build_pos_customer_payload(sale: PosSale) -> dict[str, Any]:
    """Construye el objeto `customer` oficial para documentos/notas POS.

    Cuando existe un comprador real (distinto de Consumidor Final 222222222222),
    conserva sus IDs reales de catálogo (identity_document_id, type_organization_id,
    tax_regime_id, tax_level_id, country_id, city_id, address, email, mobile) desde
    `customer_snapshot` o desde la relación `sale.customer` (recupera ventas previas
    con `customer_snapshot` vacío).
    """
    dni = str(sale.customer_dni or "222222222222").strip() or "222222222222"
    raw: dict[str, Any] = {}
    if dni != "222222222222":
        if sale.customer_id and getattr(sale, "customer", None) is not None:
            raw.update(sale.customer.to_matias_customer_payload())
        if isinstance(sale.customer_snapshot, dict) and sale.customer_snapshot:
            for k, v in sale.customer_snapshot.items():
                if v not in (None, ""):
                    raw[k] = v
    elif isinstance(sale.customer_snapshot, dict):
        raw.update(sale.customer_snapshot)

    raw_mobile = "".join(ch for ch in str(raw.get("mobile") or "") if ch.isdigit())
    if raw_mobile.startswith("57") and len(raw_mobile) == 12:
        raw_mobile = raw_mobile[2:]
    clean_mobile = raw_mobile if 7 <= len(raw_mobile) <= 15 else ""

    if dni == "222222222222":
        customer: dict[str, Any] = {
            "company_name": sale.customer_name or "Consumidor final",
            "dni": "222222222222",
            "points": 0,
        }
        if raw.get("email"):
            customer["email"] = str(raw["email"]).strip()
        if clean_mobile:
            customer["mobile"] = clean_mobile
        return customer

    customer = {
        "company_name": str(raw.get("company_name") or sale.customer_name or "").strip(),
        "dni": str(raw.get("dni") or dni).strip(),
        "points": 0,
        "identity_document_id": str(raw.get("identity_document_id") or "").strip(),
        "type_organization_id": raw.get("type_organization_id"),
        "tax_regime_id": raw.get("tax_regime_id"),
        "tax_level_id": str(raw.get("tax_level_id") or "").strip(),
        "country_id": str(raw.get("country_id") or "").strip(),
        "city_id": str(raw.get("city_id") or "").strip(),
        "address": str(raw.get("address") or "").strip(),
        "postal_code": str(raw.get("postal_code") or "").strip(),
        "email": str(raw.get("email") or "").strip(),
        "mobile": clean_mobile,
    }
    if raw.get("merchant_registration"):
        customer["merchant_registration"] = str(raw["merchant_registration"]).strip()
    return {k: v for k, v in customer.items() if v not in (None, "")}


def build_pos_document_payload(sale: PosSale, *, pos_config: PosConfig) -> dict[str, Any]:
    """Construye payload oficial MATIAS `type_document_id: 20` (P.O.S Electrónico)."""
    lines, tax_totals = _build_pos_lines_and_taxes(sale)
    payments = [
        {
            "payment_method_id": p.fiscal_payment_method_id,
            "means_payment_id": p.means_payment_id,
            "value_paid": f"{_q2(p.applied_amount):.2f}",
        }
        for p in sale.payments.filter(status=PosSalePayment.STATUS_REGISTERED)
    ]
    cashier_name = (
        f"{getattr(sale.cashier, 'first_name', '')} {getattr(sale.cashier, 'last_name', '')}".strip()
        or getattr(sale.cashier, "email", "Cajero POS")
    )
    customer = build_pos_customer_payload(sale)

    resolution_number, prefix = resolve_active_pos_resolution(
        sale.company,
        sale.register,
        pos_config,
        PosConfig.DOC_MODE_POS_EQUIVALENT,
    )

    # FAU02 / contrato MATIAS: tax_exclusive_amount es la suma de bases gravables
    # (cada línea con impuestos contada una sola vez; "0.00" cuando no hay impuestos).
    tax_exclusive_amount = sum(
        (Decimal(str(lp["line_extension_amount"])) for lp in lines if lp.get("tax_totals")),
        Decimal("0.00"),
    )

    payload: dict[str, Any] = {
        "uuid": str(sale.document_uuid),
        "type_document_id": 20,
        "operation_type_id": 1,
        "currency_id": 272,  # COP raíz obligatorio (regla DIAN FAD15a)
        "graphic_representation": 0,
        "send_email": 0,
        "payments": payments,
        "customer": customer,
        "document_signature": {
            "cashier": cashier_name[:120],
            "seller": cashier_name[:120],
        },
        "point_of_sale": {
            "cashier_name": cashier_name[:120],
            "terminal_number": (sale.register.terminal_number or "POS01")[:40],
            "cashier_type": (sale.register.cashier_type or "Caja principal")[:80],
            "sales_code": (sale.sale_number or str(sale.id)[:12])[:40],
            "address": (sale.establishment.address or sale.company.address or "Sin dirección")[:200],
            "sub_total": f"{_q2(sale.subtotal_net):.2f}",
        },
        "software_manufacturer": {
            "owner_name": (pos_config.software_owner_name or sale.company.legal_name or "NUVVI")[:160],
            "company_name": (pos_config.software_company_name or "NUVVI")[:160],
            "software_name": (pos_config.software_name or "NUVVI POS")[:160],
        },
        "lines": lines,
        "legal_monetary_totals": {
            "line_extension_amount": f"{_q2(sale.subtotal_net):.2f}",
            "tax_exclusive_amount": f"{_q2(tax_exclusive_amount):.2f}",
            "tax_inclusive_amount": f"{_q2(sale.total):.2f}",
            "payable_amount": float(_q2(sale.total)),
        },
    }
    if tax_totals:
        payload["tax_totals"] = tax_totals
    if prefix:
        payload["prefix"] = prefix
    if resolution_number:
        payload["resolution_number"] = resolution_number
    if sale.notes:
        payload["notes"] = sale.notes
    return payload


def _reserve_pos_stock_and_quota(
    *,
    sale: PosSale,
    location_id: int,
    sales_invoice: SalesInvoice | None = None,
) -> SubscriptionModuleBalance:
    quantities: dict[int, Decimal] = {}
    for line in sale.lines.all():
        if not line.variant_id:
            raise PosError("Una línea de la venta no tiene variante de inventario.", code="variant_missing")
        quantities[line.variant_id] = quantities.get(line.variant_id, Decimal("0")) + line.quantity

    for variant_id, qty in sorted(quantities.items()):
        balance = (
            StockBalance.objects.select_for_update()
            .filter(company=sale.company, variant_id=variant_id, location_id=location_id)
            .first()
        )
        if not balance:
            raise PosError("No hay existencias registradas para uno de los productos en esta caja.", code="stock_missing")
        reserved_others = (
            StockReservation.objects.filter(
                company=sale.company,
                variant_id=variant_id,
                location_id=location_id,
                status=StockReservation.STATUS_ACTIVE,
            )
            .exclude(pos_sale=sale)
            .aggregate(total=Sum("quantity"))["total"]
            or Decimal("0")
        )
        available = balance.quantity - reserved_others
        if qty > available:
            raise PosError(
                f"Stock insuficiente para completar la venta (disponible: {available}).",
                code="stock_insufficient",
                status_code=409,
            )
        StockReservation.objects.update_or_create(
            pos_sale=sale,
            variant_id=variant_id,
            location_id=location_id,
            defaults={
                "company": sale.company,
                "invoice": sales_invoice,
                "quantity": qty,
                "status": StockReservation.STATUS_ACTIVE,
                "emission_ref": sale.document_uuid,
            },
        )

    quota_balance = invoicing_emission._active_balance(sale.company)
    if not quota_balance:
        raise PosError("La empresa no tiene cupo de documentos electrónicos vigente.", code="quota_missing", status_code=402)
    if quota_balance.remaining_documents - quota_balance.committed_documents < 1:
        raise PosError("El cupo de documentos electrónicos está agotado.", code="quota_exhausted", status_code=402)
    quota_balance.committed_documents += 1
    quota_balance.save(update_fields=["committed_documents", "updated_at"])
    return quota_balance


def _validate_and_normalize_payments(
    *,
    company: Company,
    sale_total: Decimal,
    payments_input: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], Decimal, Decimal, Decimal]:
    if not isinstance(payments_input, list) or not payments_input:
        raise PosError("Debes registrar al menos un medio de pago para confirmar la venta.", code="payments_required")

    method_ids = [str(p.get("payment_method_id") or "") for p in payments_input if p.get("payment_method_id")]
    methods_map = {
        str(m.id): m
        for m in PosPaymentMethod.objects.filter(
            id__in=method_ids, company=company, environment=company.environment, is_active=True
        )
    }

    remaining = _q2(sale_total)
    normalized: list[dict[str, Any]] = []
    received_total = Decimal("0.00")
    applied_total = Decimal("0.00")
    change_total = Decimal("0.00")

    # Procesar primero medios electrónicos para que el efectivo absorba solo el saldo restante y genere el cambio.
    ordered_inputs = sorted(
        payments_input,
        key=lambda item: 1 if (methods_map.get(str(item.get("payment_method_id"))) and methods_map[str(item.get("payment_method_id"))].affects_cash_drawer) else 0,
    )

    for raw in ordered_inputs:
        pm_id = str(raw.get("payment_method_id") or "")
        pm = methods_map.get(pm_id)
        if not pm:
            raise PosError("Uno de los medios de pago seleccionados no está activo o no pertenece a la empresa.", code="invalid_payment_method")
        try:
            received = _q2(raw.get("received_amount") if raw.get("received_amount") is not None else raw.get("amount"))
        except Exception:
            raise PosError("El valor recibido del pago es inválido.", code="invalid_payment_amount")
        if received <= Decimal("0.00"):
            raise PosError("Los montos de pago deben ser mayores a cero.", code="non_positive_payment")

        ref = str(raw.get("reference") or "").strip()[:120]
        if pm.requires_reference and not ref:
            raise PosError(f"Ingresa la referencia para el pago con {pm.name}.", code="reference_required")

        if pm.affects_cash_drawer:
            applied = min(received, remaining) if remaining > Decimal("0.00") else Decimal("0.00")
            change = _q2(received - applied)
        else:
            if received > remaining:
                raise PosError(
                    f"El pago con {pm.name} ($ {received:,.2f}) supera el saldo restante ($ {remaining:,.2f}).",
                    code="electronic_overpayment",
                )
            applied = received
            change = Decimal("0.00")

        remaining = _q2(remaining - applied)
        received_total += received
        applied_total += applied
        change_total += change
        normalized.append(
            {
                "method": pm,
                "received": received,
                "applied": applied,
                "change": change,
                "reference": ref,
            }
        )

    if applied_total != _q2(sale_total):
        raise PosError(
            f"El total aplicado ($ {applied_total:,.2f}) no coincide con el total de la venta ($ {_q2(sale_total):,.2f}).",
            code="insufficient_payment",
        )
    return normalized, _q2(received_total), _q2(applied_total), _q2(change_total)


def _create_linked_fev_invoice(
    *,
    sale: PosSale,
    user,
    pos_config: PosConfig,
    location_id: int,
    simulate: bool = False,
    simulation_scenario: str = "success",
) -> tuple[SalesInvoice, InvoiceEmissionAttempt]:
    is_credit_sale = sale.credit_total > Decimal("0.00")
    inv = SalesInvoice.objects.create(
        company=sale.company,
        environment=sale.environment,
        created_by=user,
        warehouse=sale.establishment.warehouse,
        location_id=location_id,
        customer=sale.customer,
        customer_name=sale.customer_name,
        customer_dni=sale.customer_dni,
        customer_snapshot={**(sale.customer_snapshot or {}), "pos_sale_id": str(sale.id)},
        status=SalesInvoice.STATUS_PREPARED,
        payment_terms=SalesInvoice.PAYMENT_CREDIT if is_credit_sale else SalesInvoice.PAYMENT_CASH,
        credit_due_date=sale.credit_due_date if is_credit_sale else None,
        credit_days=sale.credit_days if is_credit_sale else None,
        document_uuid=sale.document_uuid,
        subtotal_gross=sale.subtotal_gross,
        line_discount_total=sale.discount_total,
        subtotal_net=sale.subtotal_net,
        tax_total=sale.tax_total,
        total=sale.total,
        global_discount_type=sale.general_discount_type,
        global_discount_value=sale.general_discount_value,
        notes=sale.notes,
        inventory_state="reserved",
        quota_state="reserved",
        quota_balance=sale.quota_balance,
    )
    for line in sale.lines.prefetch_related("taxes").all():
        inv_line = SalesInvoiceLine.objects.create(
            invoice=inv,
            position=line.position,
            product=line.product,
            variant=line.variant,
            product_name=line.product_name,
            variant_sku=line.variant_sku,
            variant_label=line.variant_label,
            description=line.notes[:255],
            unit_code=line.unit_code,
            unit_name=line.unit_name,
            quantity=line.quantity,
            unit_price=line.unit_price,
            net_unit_price=line.net_amount / line.quantity if line.quantity > 0 else line.unit_price,
            price_includes_tax=False,
            discount_amount=line.discount_amount,
            global_discount_amount=line.global_discount_amount,
            gross_amount=line.gross_amount,
            net_amount=line.net_amount,
            tax_amount=line.tax_amount,
            total=line.total,
            taxes_snapshot=line.taxes_snapshot,
        )
        for t in line.taxes.all():
            SalesInvoiceLineTax.objects.create(
                line=inv_line,
                tax_id=t.tax_id,
                code=t.code,
                name=t.name,
                rate=t.rate,
                kind=t.kind,
                taxable_base=t.taxable_base,
                amount=t.amount,
                position=t.position,
            )

    pos_idx = 0
    for p in sale.payments.filter(status=PosSalePayment.STATUS_REGISTERED):
        SalesInvoicePayment.objects.create(
            invoice=inv,
            position=pos_idx,
            payment_method_id=p.fiscal_payment_method_id,
            means_payment_id=p.means_payment_id,
            means_payment_name=p.payment_method_name,
            value_paid=p.applied_amount,
        )
        pos_idx += 1

    if is_credit_sale:
        SalesInvoicePayment.objects.create(
            invoice=inv,
            position=pos_idx,
            payment_method_id=SalesInvoicePayment.METHOD_CREDIT,
            means_payment_id=30,  # Instrumento no definido / Acuerdo mutuo para crédito DIAN
            means_payment_name="Crédito",
            value_paid=sale.credit_total,
            due_date=sale.credit_due_date,
            duration_days=sale.credit_days,
        )

    snap_res, snap_pref = _resolve_numbering_snapshot(
        sale.company, sale.environment, invoicing_fiscal.DOCUMENT_TYPE_INVOICE
    )
    resolution = {
        "resolution_number": (pos_config.fev_resolution_number or sale.register.resolution_number or snap_res or "").strip(),
        "prefix": (pos_config.fev_prefix or sale.register.prefix or snap_pref or "FEV").strip(),
    }
    payload = invoicing_fiscal.build_payload(
        inv,
        resolution,
        document_uuid=sale.document_uuid,
        graphic_representation=False,
        send_email=False,
    )
    prep = InvoiceFiscalPreparation.objects.create(
        invoice=inv,
        company=sale.company,
        created_by=user,
        invoice_version=inv.version,
        document_uuid=sale.document_uuid,
        status=InvoiceFiscalPreparation.STATUS_PREPARED,
        resolution_number=resolution["resolution_number"],
        prefix=resolution["prefix"],
        payload=payload,
    )
    attempt = InvoiceEmissionAttempt.objects.create(
        invoice=inv,
        company=sale.company,
        preparation=prep,
        created_by=user,
        attempt_number=1,
        document_uuid=sale.document_uuid,
        status=InvoiceEmissionAttempt.STATUS_QUEUED,
        simulated=simulate,
        simulation_scenario=simulation_scenario,
    )
    return inv, attempt


def confirm_pos_checkout(
    *,
    company: Company,
    register_id: str,
    user,
    idempotency_key: str,
    payments_input: list[dict[str, Any]],
    document_mode: str = "",
    sale_id: str | None = None,
    version: int | None = None,
    cart_payload: dict[str, Any] | None = None,
    credit_amount: Any = 0,
    credit_due_date: Any = None,
    credit_days: int | None = None,
    simulate: bool = False,
    simulation_scenario: str = "success",
) -> dict[str, Any]:
    try:
        idem_uuid = uuid.UUID(str(idempotency_key))
    except Exception:
        raise PosError("Identificador de idempotencia inválido.", code="invalid_idempotency_key")

    existing_attempt = (
        PosCheckoutAttempt.objects.select_related("sale")
        .filter(company=company, idempotency_key=idem_uuid, status=PosCheckoutAttempt.STATUS_CONFIRMED)
        .first()
    )
    if existing_attempt:
        sale = PosSale.objects.prefetch_related("lines__taxes", "payments", "fiscal_attempts").get(id=existing_attempt.sale_id)
        return {
            "sale": sale,
            "checkout_attempt": existing_attempt,
            "idempotent_replay": True,
        }

    # Si no viene sale_id o el cliente envía carrito, persistimos/actualizamos el borrador primero.
    if not sale_id:
        if not cart_payload:
            raise PosError("Debes indicar una venta o las líneas del carrito para cobrar.", code="sale_required")
        draft_sale = save_or_suspend_pos_sale(
            company=company,
            register_id=register_id,
            user=user,
            data=cart_payload,
            suspend=False,
        )
        sale_id = str(draft_sale.id)
        version = draft_sale.version
    elif cart_payload and cart_payload.get("lines"):
        draft_sale = save_or_suspend_pos_sale(
            company=company,
            register_id=register_id,
            user=user,
            data=cart_payload,
            sale_id=sale_id,
            suspend=False,
        )
        version = draft_sale.version

    pos_config = get_or_create_pos_config(company)
    ensure_default_pos_payment_methods(company)
    chosen_mode = document_mode or pos_config.default_document_mode
    if chosen_mode not in {PosConfig.DOC_MODE_POS_EQUIVALENT, PosConfig.DOC_MODE_FEV}:
        raise PosError("Tipo de documento fiscal inválido.", code="invalid_document_mode")

    invoice_attempt_id = None
    pos_attempt_id = None

    with transaction.atomic():
        sale = (
            PosSale.objects.select_for_update()
            .filter(id=sale_id, company=company, environment=company.environment)
            .first()
        )
        if not sale:
            raise PosError("Venta POS no encontrada.", code="sale_not_found", status_code=404)
        if sale.commercial_status not in {PosSale.COMMERCIAL_DRAFT, PosSale.COMMERCIAL_SUSPENDED}:
            raise PosError("Esta venta ya fue confirmada o descartada.", code="sale_not_editable", status_code=409)
        if version is not None and int(version) != sale.version:
            raise PosError("La venta cambió en otra sesión. Recarga el carrito antes de cobrar.", code="version_conflict", status_code=409)
        if not sale.lines.exists():
            raise PosError("Agrega al menos un producto antes de confirmar el cobro.", code="empty_cart")
        if sale.total <= Decimal("0.00"):
            raise PosError("El total de la venta debe ser mayor a cero.", code="invalid_total")

        # Verificar resolución fiscal activa ANTES de confirmar cobro o reservar inventario
        if not simulate:
            res_num_check, _ = resolve_active_pos_resolution(company, sale.register, pos_config, chosen_mode)
            if not res_num_check:
                mode_label = "DPOS (documento equivalente POS)" if chosen_mode == PosConfig.DOC_MODE_POS_EQUIVALENT else "FEV (factura electrónica de venta)"
                raise PosError(
                    f"No hay una resolución fiscal activa de {mode_label} configurada para esta caja o empresa. "
                    "Configúrala en POS → Cajas y turnos antes de cobrar.",
                    code="resolution_missing",
                    status_code=409,
                )

        register = (
            PosRegister.objects.select_related("establishment")
            .filter(id=register_id, company=company, environment=company.environment, is_active=True)
            .first()
        )
        if not register:
            raise PosError("Caja POS no encontrada o inactiva.", code="register_not_found", status_code=404)

        shift = (
            PosShift.objects.select_for_update()
            .filter(company=company, environment=company.environment, register=register, status=PosShift.STATUS_OPEN)
            .first()
        )
        if not shift:
            raise PosError("No hay un turno abierto en esta caja para registrar cobros.", code="shift_closed", status_code=409)

        location_id = register.location_id or register.establishment.default_location_id
        if not location_id:
            raise PosError("La caja no tiene una ubicación de inventario asignada.", code="location_required")

        try:
            credit_dec = _q2(credit_amount or 0)
        except Exception:
            raise PosError("El valor financiado a crédito es inválido.", code="invalid_credit_amount")
        if credit_dec < Decimal("0.00"):
            raise PosError("El valor financiado a crédito no puede ser negativo.", code="invalid_credit_amount")
        if credit_dec > sale.total:
            raise PosError("El valor financiado a crédito no puede superar el total de la venta.", code="invalid_credit_amount")

        is_credit_sale = credit_dec > Decimal("0.00")
        due_dt = None
        days_val = None
        if is_credit_sale:
            from datetime import date as _date, timedelta as _timedelta
            from apps.receivables.services import bogota_today

            if chosen_mode != PosConfig.DOC_MODE_FEV:
                raise PosError(
                    "Las ventas a crédito o mixtas en POS deben emitirse como Factura Electrónica de Venta (FEV).",
                    code="credit_requires_fev",
                    status_code=400,
                )
            clean_dni = str(sale.customer_dni or "").strip()
            if not sale.customer_id or not clean_dni or clean_dni == "222222222222":
                raise PosError(
                    "Selecciona un cliente identificado (no Consumidor final) para ventas a crédito o mixtas.",
                    code="credit_customer_required",
                    status_code=400,
                )
            today_co = bogota_today()
            if credit_due_date:
                try:
                    due_dt = credit_due_date if isinstance(credit_due_date, _date) else _date.fromisoformat(str(credit_due_date)[:10])
                except ValueError:
                    raise PosError("La fecha de vencimiento del crédito no es válida.", code="invalid_due_date")
                if due_dt < today_co:
                    raise PosError("La fecha de vencimiento del crédito no puede estar en el pasado.", code="invalid_due_date")
                days_val = max(0, (due_dt - today_co).days)
            else:
                try:
                    days_val = int(credit_days if credit_days is not None else 30)
                except (TypeError, ValueError):
                    raise PosError("El plazo de crédito en días no es válido.", code="invalid_due_date")
                if days_val < 0 or days_val > 3650:
                    raise PosError("El plazo de crédito debe estar entre 0 y 3650 días.", code="invalid_due_date")
                due_dt = today_co + _timedelta(days=days_val)

            cash_target = _q2(sale.total - credit_dec)
            if cash_target == Decimal("0.00"):
                # Venta 100% a crédito: no se permite registrar pagos ficticios en caja.
                non_zero_inputs = [
                    p for p in (payments_input or [])
                    if _q2(p.get("received_amount") if p.get("received_amount") is not None else (p.get("amount") or 0)) > Decimal("0.00")
                ]
                if non_zero_inputs:
                    raise PosError(
                        "Una venta totalmente a crédito no debe incluir pagos recibidos en caja.",
                        code="credit_payment_mismatch",
                    )
                normalized_payments = []
                received_total = Decimal("0.00")
                applied_total = Decimal("0.00")
                change_total = Decimal("0.00")
            else:
                normalized_payments, received_total, applied_total, change_total = _validate_and_normalize_payments(
                    company=company,
                    sale_total=cash_target,
                    payments_input=payments_input,
                )
        else:
            normalized_payments, received_total, applied_total, change_total = _validate_and_normalize_payments(
                company=company,
                sale_total=sale.total,
                payments_input=payments_input,
            )

        sale.document_mode = chosen_mode
        sale.document_uuid = sale.document_uuid or uuid.uuid4()
        sale.sale_number = sale.sale_number or _next_pos_sale_number(company, register)

        quota_balance = _reserve_pos_stock_and_quota(sale=sale, location_id=location_id)

        chk_attempt = PosCheckoutAttempt.objects.create(
            company=company,
            environment=company.environment,
            sale=sale,
            register=register,
            shift=shift,
            cashier=user,
            idempotency_key=idem_uuid,
            status=PosCheckoutAttempt.STATUS_CONFIRMED,
            total_amount=sale.total,
            received_total=received_total,
            applied_total=applied_total,
            change_total=change_total,
        )

        cash_drawer_delta = Decimal("0.00")
        for idx, item in enumerate(normalized_payments):
            pm: PosPaymentMethod = item["method"]
            PosSalePayment.objects.create(
                company=company,
                environment=company.environment,
                sale=sale,
                checkout_attempt=chk_attempt,
                register=register,
                shift=shift,
                cashier=user,
                payment_method=pm,
                payment_method_name=pm.name,
                category=pm.category,
                fiscal_payment_method_id=pm.fiscal_payment_method_id,
                means_payment_id=pm.means_payment_id,
                affects_cash_drawer=pm.affects_cash_drawer,
                received_amount=item["received"],
                applied_amount=item["applied"],
                change_amount=item["change"],
                reference=item["reference"],
                status=PosSalePayment.STATUS_REGISTERED,
                idempotency_key=uuid.uuid5(idem_uuid, f"pay-{idx}"),
            )
            if pm.affects_cash_drawer:
                cash_drawer_delta += item["applied"]

        if cash_drawer_delta > Decimal("0.00"):
            shift.expected_cash_amount = shift.expected_cash_amount + cash_drawer_delta
            shift.save(update_fields=["expected_cash_amount"])

        sale.register = register
        sale.establishment = register.establishment
        sale.shift = shift
        sale.commercial_status = PosSale.COMMERCIAL_CONFIRMED
        if is_credit_sale:
            sale.payment_status = PosSale.PAYMENT_CREDIT if applied_total == Decimal("0.00") else PosSale.PAYMENT_PARTIAL
        else:
            sale.payment_status = PosSale.PAYMENT_PAID
        sale.fiscal_status = PosSale.FISCAL_PROCESSING
        sale.inventory_status = PosSale.INVENTORY_RESERVED
        sale.delivery_status = PosSale.DELIVERY_COMPLETED
        sale.paid_total = applied_total
        sale.credit_total = credit_dec
        sale.credit_due_date = due_dt
        sale.credit_days = days_val
        sale.change_total = change_total
        sale.quota_balance = quota_balance
        sale.quota_state = "reserved"
        sale.confirmed_at = timezone.now()
        sale.version += 1

        if chosen_mode == PosConfig.DOC_MODE_FEV:
            inv, inv_attempt = _create_linked_fev_invoice(
                sale=sale,
                user=user,
                pos_config=pos_config,
                location_id=location_id,
                simulate=simulate,
                simulation_scenario=simulation_scenario,
            )
            sale.sales_invoice = inv
            StockReservation.objects.filter(pos_sale=sale, status=StockReservation.STATUS_ACTIVE).update(invoice=inv)
            invoice_attempt_id = inv_attempt.pk
        else:
            sale.save()
            pos_payload = build_pos_document_payload(sale, pos_config=pos_config)
            pos_attempt = PosFiscalEmissionAttempt.objects.create(
                company=company,
                environment=company.environment,
                sale=sale,
                document_mode=chosen_mode,
                attempt_number=1,
                document_uuid=sale.document_uuid,
                status=PosFiscalEmissionAttempt.STATUS_QUEUED,
                payload=pos_payload,
                simulated=simulate,
                simulation_scenario=simulation_scenario,
                created_by=user,
            )
            pos_attempt_id = pos_attempt.pk

        if chosen_mode == PosConfig.DOC_MODE_FEV:
            sale.save()

        PosSaleAudit.objects.create(
            sale=sale,
            actor=user,
            action="pos.checkout_confirmed",
            details={
                "sale_number": sale.sale_number,
                "document_mode": chosen_mode,
                "total": str(sale.total),
                "paid_total": str(applied_total),
                "credit_total": str(credit_dec),
                "credit_due_date": due_dt.isoformat() if due_dt else None,
                "change": str(change_total),
                "cash_delta": str(cash_drawer_delta),
            },
        )
        AuditLog.objects.create(
            actor=user,
            tenant=company.tenant,
            action="pos.sale_confirmed",
            entity="PosSale",
            status="success",
            message=f"Venta POS {sale.sale_number} confirmada por $ {sale.total:,.2f} ({chosen_mode}).",
            metadata={"sale_id": str(sale.id), "sale_number": sale.sale_number},
        )

    # Transmisión fiscal FUERA de transaction.atomic() para no mantener locks ante latencia externa.
    if invoice_attempt_id is not None:
        invoicing_emission.process_attempt(invoice_attempt_id, actor=user)
        _sync_sale_from_invoice(sale.id)
    elif pos_attempt_id is not None:
        process_pos_fiscal_attempt(pos_attempt_id, actor=user)

    sale = PosSale.objects.prefetch_related("lines__taxes", "payments", "fiscal_attempts").get(id=sale.id)
    return {
        "sale": sale,
        "checkout_attempt": chk_attempt,
        "idempotent_replay": False,
    }


def _sync_sale_from_invoice(sale_id) -> PosSale:
    sale = PosSale.objects.select_related("sales_invoice").get(id=sale_id)
    inv = sale.sales_invoice
    if not inv:
        return sale
    status_map = {
        SalesInvoice.STATUS_VALIDATED: PosSale.FISCAL_ACCEPTED,
        SalesInvoice.STATUS_REJECTED: PosSale.FISCAL_REJECTED,
        SalesInvoice.STATUS_UNCERTAIN: PosSale.FISCAL_UNCERTAIN,
        SalesInvoice.STATUS_SENDING: PosSale.FISCAL_PROCESSING,
    }
    sale.fiscal_status = status_map.get(inv.status, PosSale.FISCAL_PROCESSING)
    sale.fiscal_number = inv.fiscal_number or sale.fiscal_number
    sale.cude = inv.cufe or sale.cude
    sale.last_fiscal_error = inv.last_error or getattr(inv, "rejection_reason", "") or ""
    sale.quota_state = inv.quota_state or sale.quota_state
    if inv.inventory_state == "confirmed":
        sale.inventory_status = PosSale.INVENTORY_DEDUCTED
        sale.inventory_movement = inv.inventory_movement
    if inv.status == SalesInvoice.STATUS_VALIDATED and not sale.fiscal_validated_at:
        sale.fiscal_validated_at = inv.validated_at or timezone.now()
    sale.save(
        update_fields=[
            "fiscal_status",
            "fiscal_number",
            "cude",
            "last_fiscal_error",
            "quota_state",
            "inventory_status",
            "inventory_movement",
            "fiscal_validated_at",
            "updated_at",
        ]
    )
    return sale


def _confirm_pos_inventory(sale: PosSale, actor=None) -> PosSale:
    sale = PosSale.objects.get(id=sale.id)
    if sale.inventory_status == PosSale.INVENTORY_DEDUCTED:
        return sale
    if sale.sales_invoice_id:
        invoicing_emission.confirm_inventory(sale.sales_invoice, actor=actor)
        return _sync_sale_from_invoice(sale.id)

    key = uuid.uuid5(uuid.NAMESPACE_URL, f"pos-sale-stock:{sale.id}")
    existing = StockMovement.objects.filter(company=sale.company, idempotency_key=key).first()
    if existing and existing.status == StockMovement.CONFIRMED:
        PosSale.objects.filter(id=sale.id).update(
            inventory_status=PosSale.INVENTORY_DEDUCTED,
            inventory_movement=existing,
            updated_at=timezone.now(),
        )
        return PosSale.objects.get(id=sale.id)

    location_id = sale.register.location_id or sale.establishment.default_location_id
    with transaction.atomic():
        locked = PosSale.objects.select_for_update().get(id=sale.id)
        locked.stock_reservations.filter(status=StockReservation.STATUS_ACTIVE).update(
            status=StockReservation.STATUS_CONSUMED,
            consumed_at=timezone.now(),
        )
        movement = stock_services.create_draft(
            company=sale.company,
            actor=actor or sale.cashier,
            data={
                "movement_type": StockMovement.OUT,
                "reason": "Venta POS electrónica",
                "reference": sale.fiscal_number or sale.sale_number or str(sale.id),
                "observations": f"Salida por venta POS {sale.sale_number}",
                "idempotency_key": key,
                "lines": [
                    {"variant": line.variant_id, "location": location_id, "quantity": line.quantity}
                    for line in sale.lines.all()
                ],
            },
        )
        if movement.status == StockMovement.DRAFT:
            stock_services.confirm(
                company=sale.company,
                tenant=sale.company.tenant,
                movement_id=movement.pk,
                actor=actor or sale.cashier,
                audit=lambda _m: None,
            )
        locked.inventory_status = PosSale.INVENTORY_DEDUCTED
        locked.inventory_movement = movement
        locked.save(update_fields=["inventory_status", "inventory_movement", "updated_at"])
    return PosSale.objects.get(id=sale.id)


def _consume_pos_quota(sale: PosSale):
    with transaction.atomic():
        locked = PosSale.objects.select_for_update().get(id=sale.id)
        if locked.quota_state == "consumed" or not locked.quota_balance_id:
            return
        balance = SubscriptionModuleBalance.objects.select_for_update().get(pk=locked.quota_balance_id)
        if locked.quota_state == "reserved":
            balance.committed_documents = max(balance.committed_documents - 1, 0)
        if balance.consumed_documents + 1 > balance.quota:
            raise PosError("El consumo excedería el cupo contratado.", code="quota_exhausted")
        balance.consumed_documents += 1
        balance.save(update_fields=["committed_documents", "consumed_documents", "updated_at"])
        PosSale.objects.filter(id=locked.id).update(quota_state="consumed", updated_at=timezone.now())
        try:
            from apps.subscriptions.matias_quota_service import sync_subscription_counters_from_balance

            sync_subscription_counters_from_balance(locked.company)
        except Exception:
            pass


def _release_pos_quota(sale: PosSale) -> None:
    if not sale.quota_balance_id:
        return
    with transaction.atomic():
        locked = PosSale.objects.select_for_update().get(id=sale.id)
        if locked.quota_state != "reserved" or not locked.quota_balance_id:
            return
        balance = SubscriptionModuleBalance.objects.select_for_update().get(pk=locked.quota_balance_id)
        balance.committed_documents = max(balance.committed_documents - 1, 0)
        balance.save(update_fields=["committed_documents", "updated_at"])
        PosSale.objects.filter(id=locked.id).update(quota_state="released", updated_at=timezone.now())


def _apply_pos_accepted(sale: PosSale, attempt: PosFiscalEmissionAttempt, extracted: dict[str, Any], actor=None):
    data = extracted.get("raw") or {}
    fiscal = extracted.get("fiscal") or {}
    qr = data.get("qr") if isinstance(data.get("qr"), dict) else {}
    cude = extracted.get("cufe") or str(data.get("XmlDocumentKey") or "")
    fiscal_number = extracted.get("fiscal_number") or sale.fiscal_number or sale.sale_number
    now = timezone.now()

    PosFiscalEmissionAttempt.objects.filter(pk=attempt.pk).update(
        status=PosFiscalEmissionAttempt.STATUS_VALIDATED,
        provider_code=str(fiscal.get("StatusCode") or "00"),
        message=str(fiscal.get("StatusMessage") or "Documento Equivalente POS validado."),
        response_data=data,
        updated_at=now,
    )
    PosSale.objects.filter(id=sale.id).update(
        fiscal_status=PosSale.FISCAL_ACCEPTED,
        fiscal_number=fiscal_number[:40],
        cude=cude[:128],
        qr_url=str(qr.get("qrDian") or ""),
        qr_data=str(qr.get("data") or ""),
        last_fiscal_error="",
        fiscal_validated_at=now,
        updated_at=now,
    )
    _consume_pos_quota(sale)
    _confirm_pos_inventory(sale, actor=actor)
    PosSaleAudit.objects.create(
        sale=sale,
        actor=actor,
        action="pos.fiscal_accepted",
        details={"fiscal_number": fiscal_number, "cude": cude},
    )


def _simulated_pos_response(attempt: PosFiscalEmissionAttempt) -> dict[str, Any]:
    scenario = attempt.simulation_scenario or "success"
    if scenario == "timeout":
        return {"ok": False, "status_code": 0, "error_type": "TIMEOUT", "data": {}, "error": "Timeout simulado MATIAS POS."}
    if scenario == "rejected":
        return {
            "ok": False,
            "status_code": 422,
            "error_type": "HTTP_422",
            "data": {"error_code": "DIAN_POS_REJECTED", "message": "Rechazo fiscal simulado en documento POS."},
            "error": "Rechazo fiscal simulado.",
        }
    return {
        "ok": True,
        "status_code": 200,
        "data": {
            "uuid": str(uuid.uuid4()),
            "document_number": f"FPOS{attempt.attempt_number:04d}",
            "XmlDocumentKey": uuid.uuid4().hex + uuid.uuid4().hex[:32],
            "qr": {"qrDian": "https://catalogo-vpfe-hab.dian.gov.co/document/searchqr", "data": "QR_SIM"},
            "response": {"IsValid": "true", "StatusCode": "00", "StatusMessage": "Documento POS simulado aceptado."},
        },
    }


def process_pos_fiscal_attempt(attempt_id, actor=None) -> PosFiscalEmissionAttempt:
    attempt = PosFiscalEmissionAttempt.objects.select_related("sale", "company").get(pk=attempt_id)
    sale = attempt.sale
    if attempt.status in {PosFiscalEmissionAttempt.STATUS_VALIDATED, PosFiscalEmissionAttempt.STATUS_REJECTED}:
        return attempt
    if sale.fiscal_status == PosSale.FISCAL_ACCEPTED:
        PosFiscalEmissionAttempt.objects.filter(pk=attempt.pk, status=PosFiscalEmissionAttempt.STATUS_QUEUED).update(
            status=PosFiscalEmissionAttempt.STATUS_FAILED,
            message="El documento POS ya fue validado por otro intento.",
            updated_at=timezone.now(),
        )
        return PosFiscalEmissionAttempt.objects.get(pk=attempt.pk)

    claimed = PosFiscalEmissionAttempt.objects.filter(pk=attempt.pk, status=PosFiscalEmissionAttempt.STATUS_QUEUED).update(
        status=PosFiscalEmissionAttempt.STATUS_SENDING,
        updated_at=timezone.now(),
    )
    if not claimed:
        return PosFiscalEmissionAttempt.objects.get(pk=attempt.pk)

    if attempt.simulated:
        response = _simulated_pos_response(attempt)
    else:
        if not invoicing_emission.emission_enabled_for(attempt.company):
            PosFiscalEmissionAttempt.objects.filter(pk=attempt.pk).update(
                status=PosFiscalEmissionAttempt.STATUS_FAILED,
                message="Emisión POS bloqueada: el gate fiscal/UBL no está habilitado.",
                updated_at=timezone.now(),
            )
            PosSale.objects.filter(id=sale.id).update(
                fiscal_status=PosSale.FISCAL_REJECTED,
                last_fiscal_error="Emisión POS bloqueada por el gate fiscal/UBL.",
                updated_at=timezone.now(),
            )
            return PosFiscalEmissionAttempt.objects.get(pk=attempt.pk)

        try:
            connection, link = invoicing_emission._connection(attempt.company)
            token = decrypt_secret(connection.encrypted_access_token)
        except Exception:
            PosFiscalEmissionAttempt.objects.filter(pk=attempt.pk).update(
                status=PosFiscalEmissionAttempt.STATUS_UNCERTAIN,
                message="No se pudo preparar la conexión MATIAS para transmitir el documento POS.",
                updated_at=timezone.now(),
            )
            PosSale.objects.filter(id=sale.id).update(
                fiscal_status=PosSale.FISCAL_UNCERTAIN,
                last_fiscal_error="No se pudo preparar la conexión MATIAS.",
                updated_at=timezone.now(),
            )
            return PosFiscalEmissionAttempt.objects.get(pk=attempt.pk)

        query = urlencode({"client_uuid": link.matias_client_uuid})
        prior_rejected_uuid = (
            sale.fiscal_attempts.filter(status=PosFiscalEmissionAttempt.STATUS_REJECTED)
            .exclude(matias_uuid="")
            .order_by("-attempt_number")
            .values_list("matias_uuid", flat=True)
            .first()
            or ""
        )
        is_patch = bool(prior_rejected_uuid)
        endpoint = f"/auto-increment/pos-documents/{prior_rejected_uuid}?{query}" if is_patch else f"/auto-increment/pos-documents?{query}"
        method = "PATCH" if is_patch else "POST"
        try:
            response = matias_request(connection, endpoint, method=method, token=token, payload=attempt.payload, timeout=25)
        except Exception:
            response = {"ok": False, "status_code": 0, "error_type": "EXCEPTION", "data": {}, "error": "Fallo de comunicación MATIAS POS."}

    classification, code, extracted = classify_matias_response(response)
    data = extracted["raw"]
    remote_uuid = extracted["shipping_history_uuid"] or str(data.get("uuid") or "")
    zip_key = extracted["zip_key"]

    PosFiscalEmissionAttempt.objects.filter(pk=attempt.pk).update(
        http_status=response.get("status_code"),
        provider_code=code,
        matias_uuid=remote_uuid[:64],
        zip_key=zip_key[:120],
        response_data=data,
        updated_at=timezone.now(),
    )

    if classification == "accepted":
        _apply_pos_accepted(sale, attempt, extracted, actor=actor)
    elif classification == "rejected":
        msg = extract_matias_error_message(extracted, response=response, default="Documento POS rechazado por el proveedor fiscal / DIAN.")
        PosFiscalEmissionAttempt.objects.filter(pk=attempt.pk).update(
            status=PosFiscalEmissionAttempt.STATUS_REJECTED,
            message=msg,
            updated_at=timezone.now(),
        )
        PosSale.objects.filter(id=sale.id).update(
            fiscal_status=PosSale.FISCAL_REJECTED,
            last_fiscal_error=msg,
            updated_at=timezone.now(),
        )
        _release_pos_quota(sale)
        PosSaleAudit.objects.create(sale=sale, actor=actor, action="pos.fiscal_rejected", details={"code": code, "message": msg})
    else:
        msg = extract_matias_error_message(extracted, response=response, default="Respuesta fiscal POS incierta; pendiente de conciliación.")
        PosFiscalEmissionAttempt.objects.filter(pk=attempt.pk).update(
            status=PosFiscalEmissionAttempt.STATUS_UNCERTAIN,
            message=msg,
            updated_at=timezone.now(),
        )
        PosSale.objects.filter(id=sale.id).update(
            fiscal_status=PosSale.FISCAL_UNCERTAIN,
            last_fiscal_error=msg,
            updated_at=timezone.now(),
        )
        PosSaleAudit.objects.create(sale=sale, actor=actor, action="pos.fiscal_uncertain", details={"code": code, "message": msg})

    return PosFiscalEmissionAttempt.objects.get(pk=attempt.pk)


def retry_or_reconcile_pos_fiscal(
    *,
    company: Company,
    sale_id: str,
    user,
    simulate: bool = False,
    simulation_scenario: str = "success",
) -> PosSale:
    sale = (
        PosSale.objects.select_related("sales_invoice", "customer", "register", "establishment")
        .filter(id=sale_id, company=company, environment=company.environment)
        .first()
    )
    if not sale:
        raise PosError("Venta POS no encontrada.", code="sale_not_found", status_code=404)
    if sale.payment_status not in {PosSale.PAYMENT_PAID, PosSale.PAYMENT_PARTIAL, PosSale.PAYMENT_CREDIT}:
        raise PosError("Solo puedes recuperar o reintentar ventas con cobro o crédito confirmado.", code="unpaid_sale", status_code=409)
    if sale.fiscal_status == PosSale.FISCAL_ACCEPTED:
        return sale

    if sale.sales_invoice_id:
        last_inv_attempt = sale.sales_invoice.emission_attempts.order_by("-attempt_number").first()
        if sale.fiscal_status == PosSale.FISCAL_UNCERTAIN and last_inv_attempt:
            invoicing_emission.reconcile_attempt(last_inv_attempt.pk, actor=user)
            return _sync_sale_from_invoice(sale.id)
        if last_inv_attempt and last_inv_attempt.status == InvoiceEmissionAttempt.STATUS_REJECTED:
            prep = sale.sales_invoice.preparations.order_by("-created_at").first()
            next_num = last_inv_attempt.attempt_number + 1
            new_att = InvoiceEmissionAttempt.objects.create(
                invoice=sale.sales_invoice,
                company=company,
                preparation=prep,
                created_by=user,
                attempt_number=next_num,
                document_uuid=sale.document_uuid,
                status=InvoiceEmissionAttempt.STATUS_QUEUED,
                simulated=simulate,
                simulation_scenario=simulation_scenario,
            )
            invoicing_emission.process_attempt(new_att.pk, actor=user)
            return _sync_sale_from_invoice(sale.id)
        return _sync_sale_from_invoice(sale.id)

    last_att = sale.fiscal_attempts.order_by("-attempt_number").first()
    if not last_att:
        raise PosError("No hay un intento fiscal previo para esta venta.", code="attempt_not_found", status_code=404)

    # Si está incierto, conciliar primero con MATIAS sin reemitir.
    if sale.fiscal_status == PosSale.FISCAL_UNCERTAIN:
        if last_att.simulated:
            res = _simulated_pos_response(
                PosFiscalEmissionAttempt(
                    attempt_number=last_att.attempt_number,
                    simulation_scenario=simulation_scenario,
                )
            )
            classification, _, extracted = classify_matias_response(res)
            if classification == "accepted":
                _apply_pos_accepted(sale, last_att, extracted, actor=user)
        else:
            connection, link = invoicing_emission._connection(company)
            token = decrypt_secret(connection.encrypted_access_token)
            res = query_matias_status(
                connection,
                token=token,
                client_uuid=link.matias_client_uuid,
                lookup_uuid=last_att.matias_uuid or str(last_att.document_uuid),
                zip_key=last_att.zip_key,
            )
            classification = res.get("classification")
            code = str(res.get("code") or "")
            extracted = res.get("extracted") or {}
            if classification == "accepted":
                _apply_pos_accepted(sale, last_att, extracted, actor=user)
            elif classification == "rejected":
                msg = extract_matias_error_message(extracted, default="Rechazado en conciliación.")
                PosFiscalEmissionAttempt.objects.filter(pk=last_att.pk).update(
                    status=PosFiscalEmissionAttempt.STATUS_REJECTED, provider_code=code, message=msg, updated_at=timezone.now()
                )
                PosSale.objects.filter(id=sale.id).update(fiscal_status=PosSale.FISCAL_REJECTED, last_fiscal_error=msg)
        return PosSale.objects.prefetch_related("lines__taxes", "payments", "fiscal_attempts").get(id=sale.id)

    # Si fue rechazado, reconstruir payload con la resolución vigente antes de reintentar
    # (corrige ventas históricas como POS-000001 creadas antes de configurar DPOS) usando el mismo document_uuid.
    pos_config = get_or_create_pos_config(company)
    rebuilt_payload = last_att.payload or {}
    if sale.document_mode == PosConfig.DOC_MODE_POS_EQUIVALENT:
        res_num_retry, _ = resolve_active_pos_resolution(company, sale.register, pos_config, sale.document_mode)
        if not simulate and not res_num_retry:
            raise PosError(
                "No hay una resolución fiscal activa de DPOS configurada para reintentar esta venta. "
                "Configúrala en POS → Cajas y turnos y vuelve a intentarlo.",
                code="resolution_missing",
                status_code=409,
            )
        rebuilt_payload = build_pos_document_payload(sale, pos_config=pos_config)

    next_num = last_att.attempt_number + 1
    new_att = PosFiscalEmissionAttempt.objects.create(
        company=company,
        environment=company.environment,
        sale=sale,
        document_mode=sale.document_mode,
        attempt_number=next_num,
        document_uuid=sale.document_uuid,
        status=PosFiscalEmissionAttempt.STATUS_QUEUED,
        payload=rebuilt_payload,
        simulated=simulate,
        simulation_scenario=simulation_scenario,
        created_by=user,
    )
    process_pos_fiscal_attempt(new_att.pk, actor=user)
    return PosSale.objects.prefetch_related("lines__taxes", "payments", "fiscal_attempts").get(id=sale.id)
