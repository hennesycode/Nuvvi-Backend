from __future__ import annotations

from django.db.models import Q
from django.http import HttpResponse
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.invoicing.notes import NoteError
from apps.pos.models import PosReturn, PosSale
from apps.pos.print_services import (
    build_pos_return_receipt_html,
    build_pos_sale_receipt_html,
    render_pos_receipt_pdf,
    send_pos_sale_receipt_email,
)
from apps.pos.returns_services import (
    confirm_pos_return,
    get_sale_return_availability,
    retry_or_reconcile_pos_return_fiscal,
)
from apps.pos.services import PosError, get_or_create_pos_config
from apps.tenants.portal_access import resolve_portal_company


def _serialize_pos_return(ret: PosReturn) -> dict:
    return {
        "id": str(ret.id),
        "return_number": ret.return_number,
        "original_sale_id": str(ret.original_sale_id),
        "original_sale_number": ret.original_sale.sale_number,
        "original_fiscal_number": ret.original_fiscal_number,
        "original_cude": ret.original_cude,
        "original_document_mode": ret.original_sale.document_mode,
        "customer_name": ret.original_sale.customer_name,
        "customer_dni": ret.original_sale.customer_dni,
        "establishment_name": ret.establishment.name if ret.establishment_id else "",
        "register_name": ret.register.name if ret.register_id else "",
        "cashier_email": ret.cashier.email if ret.cashier_id else "",
        "operation_kind": ret.operation_kind,
        "operation_label": ret.get_operation_kind_display(),
        "note_kind": ret.note_kind,
        "reason_code": ret.reason_code,
        "reason_label": ret.reason_label,
        "notes": ret.notes,
        "return_to_inventory": ret.return_to_inventory,
        "item_condition": ret.item_condition,
        "target_location_id": ret.target_location_id,
        "inventory_movement_id": ret.inventory_movement_id,
        "electronic_note_id": str(ret.electronic_note_id) if ret.electronic_note_id else None,
        "fiscal_number": ret.fiscal_number,
        "cude": ret.cude,
        "qr_url": ret.qr_url,
        "last_fiscal_error": ret.last_fiscal_error,
        "commercial_status": ret.commercial_status,
        "fiscal_status": ret.fiscal_status,
        "refund_status": ret.refund_status,
        "inventory_status": ret.inventory_status,
        "subtotal_net": f"{ret.subtotal_net:.2f}",
        "tax_total": f"{ret.tax_total:.2f}",
        "total": f"{ret.total:.2f}",
        "refunded_total": f"{ret.refunded_total:.2f}",
        "confirmed_at": ret.confirmed_at.isoformat() if ret.confirmed_at else None,
        "fiscal_validated_at": ret.fiscal_validated_at.isoformat() if ret.fiscal_validated_at else None,
        "created_at": ret.created_at.isoformat(),
        "lines": [
            {
                "id": str(l.id),
                "original_line_id": str(l.original_line_id),
                "product_name": l.product_name,
                "variant_sku": l.variant_sku,
                "quantity": str(l.quantity),
                "unit_price": str(l.unit_price),
                "net_amount": f"{l.net_amount:.2f}",
                "tax_amount": f"{l.tax_amount:.2f}",
                "total": f"{l.total:.2f}",
            }
            for l in ret.lines.all()
        ],
        "refunds": [
            {
                "id": str(r.id),
                "payment_method_id": str(r.payment_method_id),
                "payment_method_name": r.payment_method_name,
                "affects_cash_drawer": r.affects_cash_drawer,
                "amount": f"{r.amount:.2f}",
                "reference": r.reference,
                "status": r.status,
                "refunded_at": r.refunded_at.isoformat(),
            }
            for r in ret.refunds.all()
        ],
    }


class PosSaleReturnAvailabilityView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, sale_id):
        company, _, _ = resolve_portal_company(request)
        sale = (
            PosSale.objects.prefetch_related("lines")
            .filter(id=sale_id, company=company, environment=company.environment)
            .first()
        )
        if not sale:
            return Response({"detail": "Venta POS no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        return Response(get_sale_return_availability(sale))


class PosReturnListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        qs = (
            PosReturn.objects.select_related("original_sale", "establishment", "register", "cashier")
            .prefetch_related("lines", "refunds")
            .filter(company=company, environment=company.environment)
            .order_by("-created_at")
        )
        q = (request.query_params.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(return_number__icontains=q)
                | Q(fiscal_number__icontains=q)
                | Q(original_sale__sale_number__icontains=q)
                | Q(original_fiscal_number__icontains=q)
                | Q(original_sale__customer_name__icontains=q)
                | Q(original_sale__customer_dni__icontains=q)
            )
        operation_kind = (request.query_params.get("operation_kind") or "").strip()
        if operation_kind:
            qs = qs.filter(operation_kind=operation_kind)
        fiscal_status = (request.query_params.get("fiscal_status") or "").strip()
        if fiscal_status:
            qs = qs.filter(fiscal_status=fiscal_status)
        date_from = (request.query_params.get("date_from") or "").strip()
        if date_from:
            qs = qs.filter(created_at__date__gte=date_from)
        date_to = (request.query_params.get("date_to") or "").strip()
        if date_to:
            qs = qs.filter(created_at__date__lte=date_to)

        page = max(1, int(request.query_params.get("page") or 1))
        page_size = min(100, max(1, int(request.query_params.get("page_size") or 20)))
        total = qs.count()
        items = list(qs[(page - 1) * page_size : page * page_size])
        return Response(
            {
                "count": total,
                "page": page,
                "page_size": page_size,
                "total_pages": max(1, (total + page_size - 1) // page_size),
                "results": [_serialize_pos_return(r) for r in items],
            }
        )

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        try:
            res = confirm_pos_return(
                company=company,
                sale_id=str(request.data.get("sale_id") or ""),
                register_id=str(request.data.get("register_id") or ""),
                user=request.user,
                idempotency_key=str(request.data.get("idempotency_key") or ""),
                operation_kind=str(request.data.get("operation_kind") or PosReturn.OP_PARTIAL_RETURN),
                reason_code=str(request.data.get("reason_code") or "1"),
                reason_label=str(request.data.get("reason_label") or ""),
                notes=str(request.data.get("notes") or ""),
                lines_input=request.data.get("lines"),
                return_to_inventory=bool(request.data.get("return_to_inventory", True)),
                item_condition=str(request.data.get("item_condition") or PosReturn.COND_GOOD),
                target_location_id=request.data.get("target_location_id"),
                refunds_input=request.data.get("refunds") or [],
                confirm_refund_now=bool(request.data.get("confirm_refund_now", True)),
                simulate=bool(request.data.get("simulate", False)),
                simulation_scenario=str(request.data.get("simulation_scenario") or "success"),
            )
        except (PosError, NoteError) as exc:
            if getattr(exc, "code", None) in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Nota crédito POS"),
                    status=exc.status_code,
                )
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(
            {"pos_return": _serialize_pos_return(res["pos_return"]), "idempotent_replay": res["idempotent_replay"]},
            status=status.HTTP_200_OK if res["idempotent_replay"] else status.HTTP_201_CREATED,
        )


class PosReturnDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, return_id):
        company, _, _ = resolve_portal_company(request)
        ret = (
            PosReturn.objects.select_related("original_sale", "establishment", "register", "cashier")
            .prefetch_related("lines", "refunds")
            .filter(id=return_id, company=company, environment=company.environment)
            .first()
        )
        if not ret:
            return Response({"detail": "Devolución POS no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        return Response(_serialize_pos_return(ret))


class PosReturnFiscalRecoverView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, return_id):
        company, _, _ = resolve_portal_company(request)
        try:
            ret = retry_or_reconcile_pos_return_fiscal(
                company=company,
                return_id=str(return_id),
                user=request.user,
                simulate=bool(request.data.get("simulate", False)),
                simulation_scenario=str(request.data.get("simulation_scenario") or "success"),
            )
        except (PosError, NoteError) as exc:
            if getattr(exc, "code", None) in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Nota crédito POS"),
                    status=exc.status_code,
                )
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response({"pos_return": _serialize_pos_return(ret)})


class PosSaleReceiptHtmlView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, sale_id):
        company, _, _ = resolve_portal_company(request)
        sale = (
            PosSale.objects.select_related("company", "establishment", "register", "cashier")
            .prefetch_related("lines", "payments")
            .filter(id=sale_id, company=company, environment=company.environment)
            .first()
        )
        if not sale:
            return Response({"detail": "Venta POS no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        paper = request.query_params.get("paper_size") or None
        html = build_pos_sale_receipt_html(sale, paper_size=paper)
        return HttpResponse(html, content_type="text/html; charset=utf-8")


class PosSaleReceiptPdfView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, sale_id):
        company, _, _ = resolve_portal_company(request)
        sale = (
            PosSale.objects.select_related("company", "establishment", "register", "cashier")
            .prefetch_related("lines", "payments")
            .filter(id=sale_id, company=company, environment=company.environment)
            .first()
        )
        if not sale:
            return Response({"detail": "Venta POS no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        cfg = get_or_create_pos_config(company)
        paper = request.query_params.get("paper_size") or cfg.print_paper_size
        html = build_pos_sale_receipt_html(sale, paper_size=paper, pos_config=cfg)
        try:
            pdf_bytes = render_pos_receipt_pdf(html, paper_size=paper)
        except (PosError, NoteError) as exc:
            if getattr(exc, "code", None) in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Nota crédito POS"),
                    status=exc.status_code,
                )
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        fname = f"{sale.fiscal_number or sale.sale_number or sale.id}_{paper}.pdf"
        resp = HttpResponse(pdf_bytes, content_type="application/pdf")
        resp["Content-Disposition"] = f'inline; filename="{fname}"'
        return resp


class PosSaleReceiptEmailView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, sale_id):
        company, _, _ = resolve_portal_company(request)
        sale = (
            PosSale.objects.select_related("company", "establishment", "register", "cashier")
            .prefetch_related("lines", "payments")
            .filter(id=sale_id, company=company, environment=company.environment)
            .first()
        )
        if not sale:
            return Response({"detail": "Venta POS no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        to_email = str(request.data.get("email") or (sale.customer_snapshot or {}).get("email") or "")
        try:
            res = send_pos_sale_receipt_email(sale, to_email=to_email, paper_size=request.data.get("paper_size"))
        except (PosError, NoteError) as exc:
            if getattr(exc, "code", None) in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Nota crédito POS"),
                    status=exc.status_code,
                )
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(res)


class PosReturnReceiptHtmlView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, return_id):
        company, _, _ = resolve_portal_company(request)
        ret = (
            PosReturn.objects.select_related("company", "original_sale", "establishment", "register", "cashier")
            .prefetch_related("lines", "refunds")
            .filter(id=return_id, company=company, environment=company.environment)
            .first()
        )
        if not ret:
            return Response({"detail": "Devolución POS no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        html = build_pos_return_receipt_html(ret, paper_size=request.query_params.get("paper_size") or None)
        return HttpResponse(html, content_type="text/html; charset=utf-8")


class PosReturnReceiptPdfView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, return_id):
        company, _, _ = resolve_portal_company(request)
        ret = (
            PosReturn.objects.select_related("company", "original_sale", "establishment", "register", "cashier")
            .prefetch_related("lines", "refunds")
            .filter(id=return_id, company=company, environment=company.environment)
            .first()
        )
        if not ret:
            return Response({"detail": "Devolución POS no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        cfg = get_or_create_pos_config(company)
        paper = request.query_params.get("paper_size") or cfg.print_paper_size
        html = build_pos_return_receipt_html(ret, paper_size=paper)
        try:
            pdf_bytes = render_pos_receipt_pdf(html, paper_size=paper)
        except (PosError, NoteError) as exc:
            if getattr(exc, "code", None) in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Nota crédito POS"),
                    status=exc.status_code,
                )
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        fname = f"{ret.fiscal_number or ret.return_number}_{paper}.pdf"
        resp = HttpResponse(pdf_bytes, content_type="application/pdf")
        resp["Content-Disposition"] = f'inline; filename="{fname}"'
        return resp
