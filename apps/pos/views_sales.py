from __future__ import annotations

from django.db import transaction
from django.db.models import Q
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.pos.checkout_services import (
    confirm_pos_checkout,
    ensure_default_pos_payment_methods,
    retry_or_reconcile_pos_fiscal,
    save_pos_payment_method,
)
from apps.pos.models import PosRegister, PosSale, PosSaleAudit
from apps.pos.sales_services import (
    _validate_and_calculate_lines,
    get_pos_terminal_context,
    resume_pos_sale,
    save_or_suspend_pos_sale,
    search_pos_catalog,
    toggle_pos_favorite,
)
from apps.pos.serializers import PosPaymentMethodSerializer
from apps.pos.services import PosError
from apps.tenants.portal_access import TenantUser, resolve_portal_company


def _serialize_sale(sale: PosSale) -> dict:
    from apps.receivables.models import ReceivableAccount

    rec_acc = None
    if sale.sales_invoice_id:
        rec_acc = ReceivableAccount.objects.filter(invoice_id=sale.sales_invoice_id).only("id", "balance_due", "credit_balance", "status", "due_date").first()
    if not rec_acc:
        rec_acc = ReceivableAccount.objects.filter(pos_sale_id=sale.id).only("id", "balance_due", "credit_balance", "status", "due_date").first()
    return {
        "id": str(sale.id),
        "sale_number": sale.sale_number,
        "register_id": str(sale.register_id),
        "register_name": sale.register.name if sale.register_id else "",
        "establishment_id": str(sale.establishment_id),
        "establishment_name": sale.establishment.name if sale.establishment_id else "",
        "shift_id": str(sale.shift_id) if sale.shift_id else None,
        "cashier_email": sale.cashier.email if sale.cashier_id else "",
        "customer_id": str(sale.customer_id) if sale.customer_id else None,
        "customer_name": sale.customer_name,
        "customer_dni": sale.customer_dni,
        "document_mode": sale.document_mode,
        "sales_invoice_id": str(sale.sales_invoice_id) if sale.sales_invoice_id else None,
        "document_uuid": str(sale.document_uuid) if sale.document_uuid else None,
        "fiscal_number": sale.fiscal_number,
        "cude": sale.cude,
        "qr_url": sale.qr_url,
        "last_fiscal_error": sale.last_fiscal_error,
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
        "paid_total": f"{sale.paid_total:.2f}",
        "credit_total": f"{sale.credit_total:.2f}",
        "credit_due_date": sale.credit_due_date.isoformat() if sale.credit_due_date else None,
        "credit_days": sale.credit_days,
        "receivable_account_id": str(rec_acc.id) if rec_acc else None,
        "receivable_balance_due": f"{rec_acc.balance_due:.2f}" if rec_acc else None,
        "receivable_credit_balance": f"{rec_acc.credit_balance:.2f}" if rec_acc else None,
        "receivable_status": rec_acc.status if rec_acc else None,
        "change_total": f"{sale.change_total:.2f}",
        "notes": sale.notes,
        "version": sale.version,
        "suspended_at": sale.suspended_at.isoformat() if sale.suspended_at else None,
        "confirmed_at": sale.confirmed_at.isoformat() if sale.confirmed_at else None,
        "fiscal_validated_at": sale.fiscal_validated_at.isoformat() if sale.fiscal_validated_at else None,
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
        "payments": [
            {
                "id": str(p.id),
                "payment_method_id": str(p.payment_method_id),
                "payment_method_name": p.payment_method_name,
                "category": p.category,
                "means_payment_id": p.means_payment_id,
                "affects_cash_drawer": p.affects_cash_drawer,
                "received_amount": f"{p.received_amount:.2f}",
                "applied_amount": f"{p.applied_amount:.2f}",
                "change_amount": f"{p.change_amount:.2f}",
                "reference": p.reference,
                "status": p.status,
                "paid_at": p.paid_at.isoformat(),
            }
            for p in sale.payments.all()
        ],
        "fiscal_attempts": [
            {
                "id": str(a.id),
                "attempt_number": a.attempt_number,
                "document_mode": a.document_mode,
                "status": a.status,
                "http_status": a.http_status,
                "provider_code": a.provider_code,
                "message": a.message,
                "created_at": a.created_at.isoformat(),
            }
            for a in sale.fiscal_attempts.all()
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
            if exc.code in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Documento POS"),
                    status=exc.status_code,
                )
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
            if exc.code in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Documento POS"),
                    status=exc.status_code,
                )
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
            if exc.code in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Documento POS"),
                    status=exc.status_code,
                )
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
            if exc.code in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Documento POS"),
                    status=exc.status_code,
                )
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
            if exc.code in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Documento POS"),
                    status=exc.status_code,
                )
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

    def get(self, request, sale_id):
        company, _, _ = resolve_portal_company(request)
        sale = (
            PosSale.objects.select_related("register", "establishment", "cashier")
            .prefetch_related("lines__taxes", "payments", "fiscal_attempts")
            .filter(id=sale_id, company=company, environment=company.environment)
            .first()
        )
        if not sale:
            return Response({"detail": "Venta POS no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        return Response(_serialize_sale(sale))


class PosPaymentMethodListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        methods = ensure_default_pos_payment_methods(company)
        return Response(PosPaymentMethodSerializer(methods, many=True).data)

    def post(self, request):
        company, membership, _ = resolve_portal_company(request)
        if not membership or membership.role not in {TenantUser.Role.OWNER, TenantUser.Role.ADMIN}:
            return Response({"detail": "Solo administradores pueden configurar medios de pago."}, status=status.HTTP_403_FORBIDDEN)
        try:
            obj = save_pos_payment_method(company=company, data=request.data)
        except PosError as exc:
            if exc.code in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Documento POS"),
                    status=exc.status_code,
                )
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(PosPaymentMethodSerializer(obj).data, status=status.HTTP_201_CREATED)


class PosPaymentMethodDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, method_id):
        company, membership, _ = resolve_portal_company(request)
        if not membership or membership.role not in {TenantUser.Role.OWNER, TenantUser.Role.ADMIN}:
            return Response({"detail": "Solo administradores pueden editar medios de pago."}, status=status.HTTP_403_FORBIDDEN)
        try:
            obj = save_pos_payment_method(company=company, data=request.data, method_id=str(method_id))
        except PosError as exc:
            if exc.code in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Documento POS"),
                    status=exc.status_code,
                )
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(PosPaymentMethodSerializer(obj).data)


class PosCheckoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        try:
            res = confirm_pos_checkout(
                company=company,
                register_id=str(request.data.get("register_id") or ""),
                user=request.user,
                idempotency_key=str(request.data.get("idempotency_key") or ""),
                payments_input=request.data.get("payments") or [],
                document_mode=str(request.data.get("document_mode") or ""),
                sale_id=request.data.get("sale_id"),
                version=request.data.get("version"),
                cart_payload=request.data.get("cart") or request.data,
                credit_amount=request.data.get("credit_amount", 0),
                credit_due_date=request.data.get("credit_due_date"),
                credit_days=request.data.get("credit_days"),
                simulate=bool(request.data.get("simulate", False)),
                simulation_scenario=str(request.data.get("simulation_scenario") or "success"),
            )
        except PosError as exc:
            if exc.code in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Documento POS"),
                    status=exc.status_code,
                )
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(
            {
                "sale": _serialize_sale(res["sale"]),
                "idempotent_replay": res["idempotent_replay"],
            },
            status=status.HTTP_200_OK if res["idempotent_replay"] else status.HTTP_201_CREATED,
        )


class PosSaleHistoryView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        qs = (
            PosSale.objects.select_related("register", "establishment", "cashier")
            .prefetch_related("lines__taxes", "payments", "fiscal_attempts")
            .filter(
                company=company,
                environment=company.environment,
                commercial_status__in=[PosSale.COMMERCIAL_CONFIRMED, PosSale.COMMERCIAL_CANCELLED],
            )
            .order_by("-confirmed_at", "-created_at")
        )
        q = (request.query_params.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(sale_number__icontains=q)
                | Q(fiscal_number__icontains=q)
                | Q(customer_name__icontains=q)
                | Q(customer_dni__icontains=q)
                | Q(cude__icontains=q)
            )
        fiscal_status = (request.query_params.get("fiscal_status") or "").strip()
        if fiscal_status:
            qs = qs.filter(fiscal_status=fiscal_status)
        register_id = (request.query_params.get("register_id") or "").strip()
        if register_id:
            qs = qs.filter(register_id=register_id)
        date_from = (request.query_params.get("date_from") or "").strip()
        if date_from:
            qs = qs.filter(confirmed_at__date__gte=date_from)
        date_to = (request.query_params.get("date_to") or "").strip()
        if date_to:
            qs = qs.filter(confirmed_at__date__lte=date_to)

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
                "results": [_serialize_sale(s) for s in items],
            }
        )


class PosSaleFiscalRecoverView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, sale_id):
        company, _, _ = resolve_portal_company(request)
        try:
            sale = retry_or_reconcile_pos_fiscal(
                company=company,
                sale_id=str(sale_id),
                user=request.user,
                simulate=bool(request.data.get("simulate", False)),
                simulation_scenario=str(request.data.get("simulation_scenario") or "success"),
            )
        except PosError as exc:
            if exc.code in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Documento POS"),
                    status=exc.status_code,
                )
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response({"sale": _serialize_sale(sale)})
