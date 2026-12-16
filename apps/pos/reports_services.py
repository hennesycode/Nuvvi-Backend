from __future__ import annotations

import csv
import io
import zipfile
from datetime import datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from html import escape
from typing import Any
from xml.sax.saxutils import escape as xml_escape
from zoneinfo import ZoneInfo

from django.db.models import Count, Q, Sum
from django.utils import timezone

from apps.companies.models import Company
from apps.invoicing.models import FiscalReviewRequest, StockReservation

from .models import (
    PosCashMovement,
    PosConfig,
    PosFiscalEmissionAttempt,
    PosRefund,
    PosRegister,
    PosReturn,
    PosSale,
    PosSaleLine,
    PosSalePayment,
    PosShift,
)
from .print_services import render_pos_receipt_pdf
from .services import get_or_create_pos_config, reconcile_shift_cash

BOGOTA_TZ = ZoneInfo("America/Bogota")


def _q2(val: Any) -> Decimal:
    return Decimal(str(val or "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _resolve_date_range(params: dict[str, Any]) -> tuple[datetime, datetime, str]:
    preset = str(params.get("period") or "today").strip().lower()
    now_local = timezone.now().astimezone(BOGOTA_TZ)
    today = now_local.date()

    if preset == "yesterday":
        d1 = d2 = today - timedelta(days=1)
    elif preset == "week":
        d1 = today - timedelta(days=today.weekday())
        d2 = today
    elif preset == "month":
        d1 = today.replace(day=1)
        d2 = today
    elif preset == "custom" and params.get("date_from") and params.get("date_to"):
        d1 = datetime.strptime(str(params["date_from"])[:10], "%Y-%m-%d").date()
        d2 = datetime.strptime(str(params["date_to"])[:10], "%Y-%m-%d").date()
    else:
        preset = "today"
        d1 = d2 = today

    start_dt = datetime.combine(d1, time.min, tzinfo=BOGOTA_TZ)
    end_dt = datetime.combine(d2, time.max, tzinfo=BOGOTA_TZ)
    return start_dt, end_dt, preset


def get_pos_control_center(company: Company) -> dict[str, Any]:
    now_local = timezone.now().astimezone(BOGOTA_TZ)
    day_start = datetime.combine(now_local.date(), time.min, tzinfo=BOGOTA_TZ)
    day_end = datetime.combine(now_local.date(), time.max, tzinfo=BOGOTA_TZ)

    active_registers = PosRegister.objects.filter(company=company, environment=company.environment, is_active=True).count()
    open_shifts_qs = PosShift.objects.select_related("register", "cashier").filter(
        company=company, environment=company.environment, status=PosShift.STATUS_OPEN
    )
    open_shifts_count = open_shifts_qs.count()
    active_cashiers = open_shifts_qs.values("cashier_id").distinct().count()

    today_sales = PosSale.objects.filter(
        company=company,
        environment=company.environment,
        commercial_status=PosSale.COMMERCIAL_CONFIRMED,
        confirmed_at__range=(day_start, day_end),
    )
    sales_today_total = today_sales.aggregate(t=Sum("total"))["t"] or Decimal("0.00")
    cash_today_total = (
        PosSalePayment.objects.filter(
            company=company,
            environment=company.environment,
            status=PosSalePayment.STATUS_REGISTERED,
            affects_cash_drawer=True,
            paid_at__range=(day_start, day_end),
        ).aggregate(t=Sum("applied_amount"))["t"]
        or Decimal("0.00")
    )
    closes_with_diff = (
        PosShift.objects.filter(company=company, environment=company.environment, status=PosShift.STATUS_CLOSED)
        .exclude(cash_difference=Decimal("0.00"))
        .exclude(cash_difference__isnull=True)
        .count()
    )
    pending_fiscal = PosSale.objects.filter(
        company=company,
        environment=company.environment,
        commercial_status=PosSale.COMMERCIAL_CONFIRMED,
        fiscal_status__in=[PosSale.FISCAL_PENDING, PosSale.FISCAL_PROCESSING, PosSale.FISCAL_UNCERTAIN, PosSale.FISCAL_REJECTED],
    ).count()

    return {
        "active_registers": active_registers,
        "open_shifts": open_shifts_count,
        "active_cashiers": active_cashiers,
        "sales_today_total": f"{_q2(sales_today_total):.2f}",
        "cash_today_total": f"{_q2(cash_today_total):.2f}",
        "closes_with_difference": closes_with_diff,
        "pending_fiscal_docs": pending_fiscal,
    }


def get_pos_shift_detail(company: Company, shift_id: str, user) -> dict[str, Any]:
    shift = (
        PosShift.objects.select_related("register", "register__establishment", "cashier", "authorized_by")
        .prefetch_related("cash_movements__created_by", "cash_movements__authorized_by")
        .filter(id=shift_id, company=company, environment=company.environment)
        .first()
    )
    if not shift:
        from .services import PosError

        raise PosError("Turno POS no encontrado.", code="shift_not_found", status_code=404)

    cfg = get_or_create_pos_config(company)
    from apps.tenants.models import TenantUser

    is_admin = getattr(user, "is_superuser", False) or TenantUser.objects.filter(
        tenant=company.tenant, user=user, is_active=True, role__in=[TenantUser.Role.OWNER, TenantUser.Role.ADMIN]
    ).exists()
    blind_hidden = cfg.blind_cash_count and shift.status != PosShift.STATUS_CLOSED and not is_admin

    recon = reconcile_shift_cash(shift)
    sales_qs = PosSale.objects.filter(shift=shift, commercial_status=PosSale.COMMERCIAL_CONFIRMED).order_by("-confirmed_at")[:50]
    returns_qs = PosReturn.objects.filter(shift=shift).order_by("-created_at")[:50]
    payments_by_method = (
        PosSalePayment.objects.filter(shift=shift, status=PosSalePayment.STATUS_REGISTERED)
        .values("payment_method_name", "category", "affects_cash_drawer")
        .annotate(total=Sum("applied_amount"), count=Count("id"))
    )

    return {
        "shift_id": str(shift.id),
        "shift_number": shift.shift_number,
        "status": shift.status,
        "register_name": shift.register.name,
        "establishment_name": shift.register.establishment.name,
        "cashier_email": shift.cashier.email,
        "opened_at": shift.opened_at.isoformat(),
        "closed_at": shift.closed_at.isoformat() if shift.closed_at else None,
        "blind_mode": blind_hidden,
        "reconciliation": (
            {"blind_mode": True}
            if blind_hidden
            else {k: (str(v) if isinstance(v, Decimal) else v) for k, v in recon.items()}
        ),
        "payments_by_method": [
            {
                "name": row["payment_method_name"],
                "category": row["category"],
                "affects_cash_drawer": row["affects_cash_drawer"],
                "total": f"{_q2(row['total']):.2f}",
                "count": row["count"],
            }
            for row in payments_by_method
            if not (blind_hidden and row["affects_cash_drawer"])
        ],
        "sales": [
            {
                "id": str(s.id),
                "sale_number": s.sale_number,
                "fiscal_number": s.fiscal_number,
                "fiscal_status": s.fiscal_status,
                "customer_name": s.customer_name,
                "total": f"{s.total:.2f}",
                "confirmed_at": s.confirmed_at.isoformat() if s.confirmed_at else None,
            }
            for s in sales_qs
        ],
        "returns": [
            {
                "id": str(r.id),
                "return_number": r.return_number,
                "operation_label": r.get_operation_kind_display(),
                "total": f"{r.total:.2f}",
                "fiscal_status": r.fiscal_status,
                "refund_status": r.refund_status,
            }
            for r in returns_qs
        ],
        "cash_movements": [
            {
                "id": str(m.id),
                "movement_type": m.movement_type,
                "movement_type_label": m.get_movement_type_display(),
                "amount": f"{m.amount:.2f}",
                "reason": m.reason,
                "reference": m.reference,
                "created_by_email": m.created_by.email,
                "created_at": m.created_at.isoformat(),
            }
            for m in shift.cash_movements.all()
        ],
    }


def get_pos_reports(company: Company, params: dict[str, Any]) -> dict[str, Any]:
    start_dt, end_dt, preset = _resolve_date_range(params)
    sales_qs = PosSale.objects.select_related("establishment", "register", "cashier").filter(
        company=company,
        environment=company.environment,
        commercial_status=PosSale.COMMERCIAL_CONFIRMED,
        confirmed_at__range=(start_dt, end_dt),
    )

    if params.get("establishment_id"):
        sales_qs = sales_qs.filter(establishment_id=params["establishment_id"])
    if params.get("register_id"):
        sales_qs = sales_qs.filter(register_id=params["register_id"])
    if params.get("cashier_id"):
        sales_qs = sales_qs.filter(cashier_id=params["cashier_id"])
    if params.get("document_mode"):
        sales_qs = sales_qs.filter(document_mode=params["document_mode"])
    if params.get("fiscal_status"):
        sales_qs = sales_qs.filter(fiscal_status=params["fiscal_status"])
    if params.get("payment_method_id"):
        sales_qs = sales_qs.filter(payments__payment_method_id=params["payment_method_id"]).distinct()

    agg = sales_qs.aggregate(
        gross=Sum("subtotal_gross"),
        discounts=Sum("discount_total"),
        total=Sum("total"),
        count=Count("id"),
    )
    gross_sales = _q2(agg["total"] or 0)
    discounts_total = _q2(agg["discounts"] or 0)
    sales_count = int(agg["count"] or 0)

    returns_qs = PosReturn.objects.filter(
        company=company,
        environment=company.environment,
        note_kind=PosReturn.NOTE_CREDIT,
        created_at__range=(start_dt, end_dt),
    ).exclude(commercial_status="cancelled")
    if params.get("establishment_id"):
        returns_qs = returns_qs.filter(establishment_id=params["establishment_id"])
    if params.get("register_id"):
        returns_qs = returns_qs.filter(register_id=params["register_id"])

    returns_total = _q2(returns_qs.aggregate(t=Sum("total"))["t"] or 0)
    net_sales = _q2(gross_sales - returns_total)
    avg_ticket = _q2(gross_sales / sales_count) if sales_count > 0 else Decimal("0.00")

    payments_qs = PosSalePayment.objects.filter(sale__in=sales_qs, status=PosSalePayment.STATUS_REGISTERED)
    collected_total = _q2(payments_qs.aggregate(t=Sum("applied_amount"))["t"] or 0)
    cash_collected = _q2(payments_qs.filter(affects_cash_drawer=True).aggregate(t=Sum("applied_amount"))["t"] or 0)

    pending_docs = sales_qs.filter(
        fiscal_status__in=[PosSale.FISCAL_PENDING, PosSale.FISCAL_PROCESSING, PosSale.FISCAL_UNCERTAIN, PosSale.FISCAL_REJECTED]
    ).count()

    # Desglose por medios de pago (distribuye pagos combinados por sus valores reales)
    by_payment_method = [
        {
            "name": row["payment_method_name"],
            "category": row["category"],
            "total": f"{_q2(row['total']):.2f}",
            "count": row["count"],
        }
        for row in payments_qs.values("payment_method_name", "category").annotate(total=Sum("applied_amount"), count=Count("id")).order_by("-total")
    ]

    by_establishment = [
        {"name": row["establishment__name"], "total": f"{_q2(row['total']):.2f}", "count": row["count"]}
        for row in sales_qs.values("establishment__name").annotate(total=Sum("total"), count=Count("id")).order_by("-total")
    ]
    by_register = [
        {"name": row["register__name"], "total": f"{_q2(row['total']):.2f}", "count": row["count"]}
        for row in sales_qs.values("register__name").annotate(total=Sum("total"), count=Count("id")).order_by("-total")
    ]
    by_cashier = [
        {"name": row["cashier__email"], "total": f"{_q2(row['total']):.2f}", "count": row["count"]}
        for row in sales_qs.values("cashier__email").annotate(total=Sum("total"), count=Count("id")).order_by("-total")
    ]
    by_document_mode = [
        {"mode": row["document_mode"], "total": f"{_q2(row['total']):.2f}", "count": row["count"]}
        for row in sales_qs.values("document_mode").annotate(total=Sum("total"), count=Count("id"))
    ]

    top_products = [
        {
            "product_name": row["product_name"],
            "variant_sku": row["variant_sku"],
            "quantity": str(row["qty"]),
            "total": f"{_q2(row['total']):.2f}",
        }
        for row in PosSaleLine.objects.filter(sale__in=sales_qs)
        .values("product_name", "variant_sku")
        .annotate(qty=Sum("quantity"), total=Sum("total"))
        .order_by("-total")[:15]
    ]

    shifts_qs = PosShift.objects.select_related("register", "register__establishment", "cashier").filter(
        company=company, environment=company.environment, opened_at__range=(start_dt, end_dt)
    )
    if params.get("register_id"):
        shifts_qs = shifts_qs.filter(register_id=params["register_id"])
    if params.get("establishment_id"):
        shifts_qs = shifts_qs.filter(register__establishment_id=params["establishment_id"])

    shortages_total = _q2(shifts_qs.filter(cash_difference__lt=0).aggregate(t=Sum("cash_difference"))["t"] or 0)
    overages_total = _q2(shifts_qs.filter(cash_difference__gt=0).aggregate(t=Sum("cash_difference"))["t"] or 0)

    fiscal_summary = {
        "pos_accepted": sales_qs.filter(document_mode="pos_equivalent", fiscal_status=PosSale.FISCAL_ACCEPTED).count(),
        "fev_accepted": sales_qs.filter(document_mode="fev", fiscal_status=PosSale.FISCAL_ACCEPTED).count(),
        "notes_accepted": returns_qs.filter(fiscal_status=PosSale.FISCAL_ACCEPTED).count(),
        "rejected": sales_qs.filter(fiscal_status=PosSale.FISCAL_REJECTED).count(),
        "pending_or_uncertain": sales_qs.filter(fiscal_status__in=[PosSale.FISCAL_PENDING, PosSale.FISCAL_PROCESSING, PosSale.FISCAL_UNCERTAIN]).count(),
    }

    return {
        "period": preset,
        "timezone": "America/Bogota",
        "date_from": start_dt.date().isoformat(),
        "date_to": end_dt.date().isoformat(),
        "kpis": {
            "gross_sales": f"{gross_sales:.2f}",
            "discounts_total": f"{discounts_total:.2f}",
            "returns_total": f"{returns_total:.2f}",
            "net_sales": f"{net_sales:.2f}",
            "collected_total": f"{collected_total:.2f}",
            "cash_collected_net": f"{cash_collected:.2f}",
            "average_ticket": f"{avg_ticket:.2f}",
            "sales_count": sales_count,
            "pending_fiscal_docs": pending_docs,
        },
        "by_payment_method": by_payment_method,
        "by_establishment": by_establishment,
        "by_register": by_register,
        "by_cashier": by_cashier,
        "by_document_mode": by_document_mode,
        "top_products": top_products,
        "cash_control": {
            "open_shifts": shifts_qs.filter(status=PosShift.STATUS_OPEN).count(),
            "closed_shifts": shifts_qs.filter(status=PosShift.STATUS_CLOSED).count(),
            "shortages_total": f"{shortages_total:.2f}",
            "overages_total": f"{overages_total:.2f}",
        },
        "fiscal_summary": fiscal_summary,
    }


def _build_minimal_xlsx(rows: list[list[str]]) -> bytes:
    """Genera un archivo .xlsx OOXML válido sin dependencias externas."""
    buf = io.BytesIO()
    row_xml = []
    for r_idx, row in enumerate(rows, start=1):
        cells = []
        for c_idx, val in enumerate(row, start=1):
            col_letter = chr(64 + c_idx) if c_idx <= 26 else f"A{chr(64 + c_idx - 26)}"
            cells.append(f'<c r="{col_letter}{r_idx}" t="inlineStr"><is><t>{xml_escape(str(val))}</t></is></c>')
        row_xml.append(f'<row r="{r_idx}">{"".join(cells)}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(row_xml)}</sheetData></worksheet>'
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Reportes POS" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '</Relationships>'
    )
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


def export_pos_reports(company: Company, params: dict[str, Any], fmt: str = "csv") -> tuple[bytes, str, str]:
    report = get_pos_reports(company, params)
    k = report["kpis"]
    rows = [
        ["Reporte POS NUVVI", company.legal_name, f"{report['date_from']} a {report['date_to']}", "Zona horaria: America/Bogota"],
        [],
        ["Indicador", "Valor"],
        ["Ventas brutas", k["gross_sales"]],
        ["Descuentos", k["discounts_total"]],
        ["Devoluciones", k["returns_total"]],
        ["Ventas netas", k["net_sales"]],
        ["Total cobrado", k["collected_total"]],
        ["Efectivo neto recibido", k["cash_collected_net"]],
        ["Ticket promedio", k["average_ticket"]],
        ["Documentos pendientes", str(k["pending_fiscal_docs"])],
        [],
        ["Medio de pago", "Cantidad", "Total"],
        *[[p["name"], str(p["count"]), p["total"]] for p in report["by_payment_method"]],
        [],
        ["Producto", "SKU", "Cantidad", "Total"],
        *[[p["product_name"], p["variant_sku"], p["quantity"], p["total"]] for p in report["top_products"]],
    ]

    if fmt == "xlsx":
        return (
            _build_minimal_xlsx(rows),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            f"reporte_pos_{report['date_from']}_{report['date_to']}.xlsx",
        )
    if fmt == "pdf":
        tr_html = "".join(f"<tr>{''.join(f'<td>{escape(str(c))}</td>' for c in r)}</tr>" for r in rows if r)
        html = f"<!DOCTYPE html><html><head><meta charset='utf-8'><style>body{{font-family:Arial,sans-serif;font-size:11px;}}table{{width:100%;border-collapse:collapse;}}td{{border-bottom:1px solid #E5E7EB;padding:4px 6px;}}</style></head><body><h2>Reporte POS — {escape(company.legal_name)}</h2><table>{tr_html}</table></body></html>"
        return (
            render_pos_receipt_pdf(html, paper_size=PosConfig.PAPER_LETTER),
            "application/pdf",
            f"reporte_pos_{report['date_from']}_{report['date_to']}.pdf",
        )

    csv_buf = io.StringIO()
    writer = csv.writer(csv_buf)
    writer.writerows(rows)
    return csv_buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8", f"reporte_pos_{report['date_from']}_{report['date_to']}.csv"


def get_pos_smart_recovery_summary(company: Company) -> dict[str, Any]:
    """Diagnostica operaciones POS pendientes, reservas, notas, reintegros y diferencias de caja."""
    pending_sales = PosSale.objects.filter(
        company=company,
        environment=company.environment,
        commercial_status=PosSale.COMMERCIAL_CONFIRMED,
        fiscal_status__in=[PosSale.FISCAL_PENDING, PosSale.FISCAL_PROCESSING, PosSale.FISCAL_UNCERTAIN, PosSale.FISCAL_REJECTED],
    ).order_by("-confirmed_at")[:30]

    pending_returns = PosReturn.objects.filter(
        company=company,
        environment=company.environment,
        fiscal_status__in=[PosSale.FISCAL_PENDING, PosSale.FISCAL_PROCESSING, PosSale.FISCAL_UNCERTAIN, PosSale.FISCAL_REJECTED],
    ).order_by("-created_at")[:30]

    pending_refunds = PosReturn.objects.filter(
        company=company, environment=company.environment, refund_status=PosReturn.REFUND_PENDING
    ).count()

    active_reservations = StockReservation.objects.filter(
        company=company, pos_sale__isnull=False, status=StockReservation.STATUS_ACTIVE
    ).count()

    issues = []
    for s in pending_sales:
        issues.append(
            {
                "entity_type": "pos_sale",
                "entity_id": str(s.id),
                "reference": s.sale_number,
                "fiscal_status": s.fiscal_status,
                "cause": s.last_fiscal_error or "Documento POS pendiente de validación fiscal definitiva.",
                "responsible": "NUVVI" if s.fiscal_status in {PosSale.FISCAL_PROCESSING, PosSale.FISCAL_UNCERTAIN} else "Usuario / Administrador",
                "next_action": "reconcile_or_retry",
                "updated_at": s.updated_at.isoformat(),
            }
        )
    for r in pending_returns:
        issues.append(
            {
                "entity_type": "pos_return",
                "entity_id": str(r.id),
                "reference": r.return_number,
                "fiscal_status": r.fiscal_status,
                "cause": r.last_fiscal_error or "Nota de ajuste POS pendiente de conciliación.",
                "responsible": "NUVVI" if r.fiscal_status in {PosSale.FISCAL_PROCESSING, PosSale.FISCAL_UNCERTAIN} else "Usuario / Administrador",
                "next_action": "reconcile_or_retry_return",
                "updated_at": r.updated_at.isoformat(),
            }
        )

    return {
        "counts": {
            "pending_sales": pending_sales.count(),
            "pending_returns": pending_returns.count(),
            "pending_refunds": pending_refunds,
            "active_reservations": active_reservations,
        },
        "issues": issues,
    }


def get_global_pos_supervision() -> dict[str, Any]:
    """Supervisión administrativa global POS reutilizando FiscalReviewRequest y Smart Recovery."""
    companies_with_pos = PosSale.objects.values("company_id", "company__legal_name", "company__nit").annotate(
        total_sales=Count("id"),
        pending_docs=Count(
            "id",
            filter=Q(
                commercial_status=PosSale.COMMERCIAL_CONFIRMED,
                fiscal_status__in=[PosSale.FISCAL_PROCESSING, PosSale.FISCAL_UNCERTAIN, PosSale.FISCAL_REJECTED],
            ),
        ),
    )
    stuck_attempts = PosFiscalEmissionAttempt.objects.filter(
        status__in=[PosFiscalEmissionAttempt.STATUS_SENDING, PosFiscalEmissionAttempt.STATUS_UNCERTAIN]
    ).count()
    review_requests = FiscalReviewRequest.objects.filter(status="open").count()
    return {
        "companies": [
            {
                "company_id": str(c["company_id"]),
                "legal_name": c["company__legal_name"],
                "nit": c["company__nit"],
                "total_sales": c["total_sales"],
                "pending_docs": c["pending_docs"],
            }
            for c in companies_with_pos
        ],
        "stuck_pos_attempts": stuck_attempts,
        "open_fiscal_review_requests": review_requests,
    }
