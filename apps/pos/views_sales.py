from __future__ import annotations

from django.db import transaction
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.pos.models import PosRegister, PosSale, PosSaleAudit
from apps.pos.sales_services import (
    _validate_and_calculate_lines,
    get_pos_terminal_context,
    resume_pos_sale,
    save_or_suspend_pos_sale,
    search_pos_catalog,
    toggle_pos_favorite,
)
from apps.pos.services import PosError
from apps.tenants.portal_access import resolve_portal_company


def _serialize_sale(sale: PosSale) -> dict:
    return {
        "id": str(sale.id),
        "register_id": str(sale.register_id),
        "establishment_id": str(sale.establishment_id),
        "shift_id": str(sale.shift_id) if sale.shift_id else None,
        "customer_id": str(sale.customer_id) if sale.customer_id else None,
        "customer_name": sale.customer_name,
        "customer_dni": sale.customer_dni,
        "document_mode": sale.document_mode,
        "commercial_status": sale.commercial_status,
        "payment_status": sale.payment_status,
        "fiscal_status": sale.fiscal_status,
        "inventory_status": sale.inventory_status,
        "delivery_status": sale.delivery_status,
        "general_discount_type": sale.general_discount_type,
        "general_discount_value": str(sale.general_discount_value),
        "subtotal_gross": f"{sale.subtotal_gross:.2f}",
        "discount_total": f"{sale.discount_total:.2f}",
        "subtotal_net": f"{sale.subtotal_net:.2f}",
        "tax_total": f"{sale.tax_total:.2f}",
        "total": f"{sale.total:.2f}",
        "notes": sale.notes,
        "version": sale.version,
        "suspended_at": sale.suspended_at.isoformat() if sale.suspended_at else None,
        "updated_at": sale.updated_at.isoformat(),
        "lines": [
            {
                "id": str(l.id),
                "product_id": l.product_id,
                "variant_id": l.variant_id,
                "product_name": l.product_name,
                "variant_sku": l.variant_sku,
                "variant_label": l.variant_label,
                "barcode": l.barcode,
                "unit_code": l.unit_code,
                "unit_name": l.unit_name,
                "allow_decimal_quantity": l.allow_decimal_quantity,
                "quantity": str(l.quantity),
                "unit_price": str(l.unit_price),
                "original_unit_price": str(l.original_unit_price),
                "price_overridden": l.price_overridden,
                "price_includes_tax": l.price_includes_tax,
                "discount_type": l.discount_type,
                "discount_value": str(l.discount_value),
                "discount_amount": f"{l.discount_amount:.2f}",
                "gross_amount": f"{l.gross_amount:.2f}",
                "net_amount": f"{l.net_amount:.2f}",
                "tax_amount": f"{l.tax_amount:.2f}",
                "total": f"{l.total:.2f}",
                "taxes_snapshot": l.taxes_snapshot,
                "notes": l.notes,
            }
            for l in sale.lines.all()
        ],
    }


class PosTerminalContextView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        return Response(get_pos_terminal_context(company, request.user))


class PosCatalogSearchView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        reg_id = request.query_params.get("register_id")
        register = None
        if reg_id:
            register = PosRegister.objects.select_related("establishment").filter(
                id=reg_id, company=company, environment=company.environment
            ).first()
        data = search_pos_catalog(
            company=company,
            register=register,
            query=request.query_params.get("q") or "",
            category_id=request.query_params.get("category_id") or "",
            favorites_only=request.query_params.get("favorites_only") == "1",
            page=int(request.query_params.get("page") or 1),
            page_size=int(request.query_params.get("page_size") or 24),
        )
        return Response(data)


class PosFavoriteToggleView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        try:
            is_fav = toggle_pos_favorite(
                company=company,
                product_id=int(request.data.get("product_id") or 0),
                variant_id=int(request.data["variant_id"]) if request.data.get("variant_id") else None,
                user=request.user,
            )
        except PosError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response({"is_favorite": is_fav})


class PosSaleCalculateView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        register = PosRegister.objects.select_related("establishment").filter(
            id=request.data.get("register_id"), company=company, environment=company.environment
        ).first()
        if not register:
            return Response({"detail": "Caja POS inválida."}, status=status.HTTP_404_NOT_FOUND)
        try:
            _, money = _validate_and_calculate_lines(
                company=company,
                register=register,
                raw_lines=request.data.get("lines") or [],
                general_discount_type=str(request.data.get("general_discount_type") or ""),
                general_discount_value=str(request.data.get("general_discount_value") or "0"),
                user=request.user,
            )
        except PosError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(
            {
                "subtotal_gross": f"{money['subtotal_gross']:.2f}",
                "discount_total": f"{(money['line_discount_total'] + money['global_discount_total']):.2f}",
                "subtotal_net": f"{money['subtotal_net']:.2f}",
                "tax_total": f"{money['tax_total']:.2f}",
                "total": f"{money['total']:.2f}",
            }
        )


class PosSaleListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        status_filter = request.query_params.get("status") or PosSale.COMMERCIAL_SUSPENDED
        qs = (
            PosSale.objects.prefetch_related("lines")
            .filter(company=company, environment=company.environment, commercial_status=status_filter)
            .order_by("-updated_at")[:50]
        )
        return Response({"results": [_serialize_sale(s) for s in qs]})

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        try:
            sale = save_or_suspend_pos_sale(
                company=company,
                register_id=str(request.data.get("register_id") or ""),
                user=request.user,
                data=request.data,
                suspend=bool(request.data.get("suspend", True)),
            )
        except PosError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(_serialize_sale(sale), status=status.HTTP_201_CREATED)


class PosSaleDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, sale_id):
        company, _, _ = resolve_portal_company(request)
        try:
            res = resume_pos_sale(
                company=company,
                sale_id=str(sale_id),
                register_id=request.data.get("register_id"),
                user=request.user,
            )
        except PosError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response({"sale": _serialize_sale(res["sale"]), "stock_warnings": res["stock_warnings"]})

    def patch(self, request, sale_id):
        company, _, _ = resolve_portal_company(request)
        try:
            sale = save_or_suspend_pos_sale(
                company=company,
                register_id=str(request.data.get("register_id") or ""),
                user=request.user,
                data=request.data,
                suspend=bool(request.data.get("suspend", False)),
                sale_id=str(sale_id),
            )
        except PosError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(_serialize_sale(sale))

    def delete(self, request, sale_id):
        company, _, _ = resolve_portal_company(request)
        with transaction.atomic():
            sale = (
                PosSale.objects.select_for_update()
                .filter(id=sale_id, company=company, environment=company.environment)
                .first()
            )
            if not sale:
                return Response({"detail": "Venta no encontrada."}, status=status.HTTP_404_NOT_FOUND)
            sale.commercial_status = PosSale.COMMERCIAL_DISCARDED
            sale.save(update_fields=["commercial_status", "updated_at"])
            PosSaleAudit.objects.create(sale=sale, actor=request.user, action="sale.discarded")
        return Response(status=status.HTTP_204_NO_CONTENT)
