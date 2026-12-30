from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Q, Sum
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.receivables.models import CustomerPayment, ReceivableAccount
from apps.receivables.receipts import render_collection_receipt_bytes
from apps.receivables.serializers import (
    CustomerPaymentSerializer,
    ReceivableAccountDetailSerializer,
    ReceivableAccountSerializer,
)
from apps.receivables.services import (
    ReceivableError,
    ZERO,
    get_payment_means_options,
    register_payment,
    reverse_payment,
    sync_account_statuses_for_company,
)
from apps.tenants.models import TenantUser
from apps.tenants.portal_access import resolve_portal_company

WRITE_ROLES = {TenantUser.Role.OWNER, TenantUser.Role.ADMIN, TenantUser.Role.ACCOUNTANT, TenantUser.Role.SELLER, TenantUser.Role.CASHIER}
REVERSE_ROLES = {TenantUser.Role.OWNER, TenantUser.Role.ADMIN, TenantUser.Role.ACCOUNTANT}

SORT_MAP = {
    "due_date": "due_date",
    "-due_date": "-due_date",
    "balance_due": "balance_due",
    "-balance_due": "-balance_due",
    "original_amount": "original_amount",
    "-original_amount": "-original_amount",
    "customer_name": "customer_name",
    "-customer_name": "-customer_name",
    "issue_date": "issue_date",
    "-issue_date": "-issue_date",
}


class ReceivablePaymentMeansView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        resolve_portal_company(request)
        return Response({"results": get_payment_means_options()})


class ReceivableSummaryView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        sync_account_statuses_for_company(company)
        today = timezone.localdate()
        soon = today + timedelta(days=7)

        date_from_raw = str(request.query_params.get("date_from") or "").strip()
        date_to_raw = str(request.query_params.get("date_to") or "").strip()
        try:
            period_start = date.fromisoformat(date_from_raw[:10]) if date_from_raw else today.replace(day=1)
            period_end = date.fromisoformat(date_to_raw[:10]) if date_to_raw else today
        except ValueError:
            period_start, period_end = today.replace(day=1), today

        qs = ReceivableAccount.objects.filter(company=company, environment=company.environment).exclude(
            status=ReceivableAccount.STATUS_CANCELLED
        )
        open_qs = qs.filter(balance_due__gt=ZERO)

        total_balance = open_qs.aggregate(s=Sum("balance_due"))["s"] or ZERO
        overdue_qs = open_qs.filter(due_date__lt=today)
        overdue_balance = overdue_qs.aggregate(s=Sum("balance_due"))["s"] or ZERO
        due_soon_balance = open_qs.filter(due_date__gte=today, due_date__lte=soon).aggregate(s=Sum("balance_due"))["s"] or ZERO
        credit_balance_total = qs.aggregate(s=Sum("credit_balance"))["s"] or ZERO

        collected_period = (
            CustomerPayment.objects.filter(
                company=company,
                environment=company.environment,
                status=CustomerPayment.STATUS_ACTIVE,
                payment_date__gte=period_start,
                payment_date__lte=period_end,
            ).aggregate(s=Sum("amount"))["s"]
            or ZERO
        )

        aging = {
            "current": str(open_qs.filter(due_date__gte=today).aggregate(s=Sum("balance_due"))["s"] or ZERO),
            "1_30": str(open_qs.filter(due_date__lt=today, due_date__gte=today - timedelta(days=30)).aggregate(s=Sum("balance_due"))["s"] or ZERO),
            "31_60": str(open_qs.filter(due_date__lt=today - timedelta(days=30), due_date__gte=today - timedelta(days=60)).aggregate(s=Sum("balance_due"))["s"] or ZERO),
            "61_90": str(open_qs.filter(due_date__lt=today - timedelta(days=60), due_date__gte=today - timedelta(days=90)).aggregate(s=Sum("balance_due"))["s"] or ZERO),
            "90_plus": str(open_qs.filter(due_date__lt=today - timedelta(days=90)).aggregate(s=Sum("balance_due"))["s"] or ZERO),
        }

        return Response(
            {
                "total_balance": f"{total_balance:.2f}",
                "overdue_balance": f"{overdue_balance:.2f}",
                "due_soon_balance": f"{due_soon_balance:.2f}",
                "collected_period": f"{collected_period:.2f}",
                "credit_balance_total": f"{credit_balance_total:.2f}",
                "open_count": open_qs.count(),
                "overdue_count": overdue_qs.count(),
                "paid_count": qs.filter(status=ReceivableAccount.STATUS_PAID).count(),
                "period_start": period_start.isoformat(),
                "period_end": period_end.isoformat(),
                "aging": aging,
            }
        )


class ReceivableFiltersView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        qs = ReceivableAccount.objects.filter(company=company, environment=company.environment)
        customers = (
            qs.exclude(customer_id__isnull=True)
            .values("customer_id", "customer_name")
            .distinct()
            .order_by("customer_name")
        )
        locations = (
            qs.exclude(location_id__isnull=True)
            .values("location_id", "location__name")
            .distinct()
            .order_by("location__name")
        )
        return Response(
            {
                "customers": [{"id": str(c["customer_id"]), "name": c["customer_name"]} for c in customers],
                "locations": [{"id": str(l["location_id"]), "name": l["location__name"]} for l in locations],
            }
        )


class ReceivableAccountListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        sync_account_statuses_for_company(company)
        qs = ReceivableAccount.objects.select_related("location", "customer").filter(
            company=company, environment=company.environment
        )

        status_filter = str(request.query_params.get("status") or "").strip().lower()
        if status_filter:
            qs = qs.filter(status=status_filter)

        customer_id = str(request.query_params.get("customer_id") or "").strip()
        if customer_id:
            qs = qs.filter(customer_id=customer_id)

        location_id = str(request.query_params.get("location_id") or "").strip()
        if location_id:
            qs = qs.filter(location_id=location_id)

        date_from = str(request.query_params.get("date_from") or "").strip()
        if date_from:
            qs = qs.filter(due_date__gte=date_from[:10])

        date_to = str(request.query_params.get("date_to") or "").strip()
        if date_to:
            qs = qs.filter(due_date__lte=date_to[:10])

        search = str(request.query_params.get("query") or "").strip()
        if search:
            qs = qs.filter(
                Q(source_number__icontains=search)
                | Q(customer_name__icontains=search)
                | Q(customer_dni__icontains=search)
            )

        sort_key = str(request.query_params.get("sort") or "due_date").strip()
        qs = qs.order_by(SORT_MAP.get(sort_key, "due_date"), "-created_at")

        try:
            page = max(1, int(request.query_params.get("page") or 1))
            page_size = min(100, max(5, int(request.query_params.get("page_size") or 20)))
        except ValueError:
            page, page_size = 1, 20

        total = qs.count()
        offset = (page - 1) * page_size
        rows = qs[offset : offset + page_size]

        return Response(
            {
                "count": total,
                "page": page,
                "page_size": page_size,
                "results": ReceivableAccountSerializer(rows, many=True).data,
            }
        )


class ReceivableAccountDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, account_id):
        company, _, _ = resolve_portal_company(request)
        sync_account_statuses_for_company(company)
        account = (
            ReceivableAccount.objects.select_related("location", "customer")
            .prefetch_related("adjustments", "applications__payment")
            .filter(id=account_id, company=company, environment=company.environment)
            .first()
        )
        if not account:
            return Response({"detail": "Cuenta por cobrar no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        return Response(ReceivableAccountDetailSerializer(account).data)


class ReceivableByInvoiceView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, invoice_id):
        company, _, _ = resolve_portal_company(request)
        sync_account_statuses_for_company(company)
        account = (
            ReceivableAccount.objects.select_related("location", "customer")
            .prefetch_related("adjustments", "applications__payment")
            .filter(invoice_id=invoice_id, company=company, environment=company.environment)
            .first()
        )
        if not account:
            return Response({"has_receivable": False, "account": None})
        return Response({"has_receivable": True, "account": ReceivableAccountDetailSerializer(account).data})


class ReceivablePaymentCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, account_id):
        company, _, _ = resolve_portal_company(request, allowed_roles=WRITE_ROLES)
        idem = request.headers.get("Idempotency-Key") or request.data.get("idempotency_key")
        try:
            payment, account, created = register_payment(
                company=company,
                account_id=account_id,
                amount_raw=request.data.get("amount"),
                payment_date_raw=request.data.get("payment_date"),
                means_payment_id=request.data.get("means_payment_id", 10),
                reference=str(request.data.get("reference") or ""),
                notes=str(request.data.get("notes") or ""),
                idempotency_key=str(idem) if idem else None,
                actor=request.user,
            )
        except ReceivableError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)

        return Response(
            {
                "created": created,
                "payment": CustomerPaymentSerializer(payment).data,
                "account": ReceivableAccountDetailSerializer(account).data,
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class ReceivablePaymentReverseView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, payment_id):
        company, _, _ = resolve_portal_company(request, allowed_roles=REVERSE_ROLES)
        try:
            payment, account, rev = reverse_payment(
                company=company,
                payment_id=payment_id,
                reason=str(request.data.get("reason") or ""),
                actor=request.user,
            )
        except ReceivableError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)

        return Response(
            {
                "reversal_id": str(rev.id),
                "payment": CustomerPaymentSerializer(payment).data,
                "account": ReceivableAccountDetailSerializer(account).data,
            }
        )


class ReceivablePaymentReceiptView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, payment_id):
        company, _, _ = resolve_portal_company(request)
        payment = (
            CustomerPayment.objects.select_related("company")
            .prefetch_related("applications__account")
            .filter(id=payment_id, company=company, environment=company.environment)
            .first()
        )
        if not payment:
            return Response({"detail": "Comprobante no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        content, content_type, ext = render_collection_receipt_bytes(payment)
        resp = HttpResponse(content, content_type=content_type)
        resp["Content-Disposition"] = f'attachment; filename="Comprobante_{payment.receipt_number}.{ext}"'
        return resp
