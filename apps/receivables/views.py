from __future__ import annotations

import uuid
from datetime import date, timedelta

from django.db.models import Q, Sum
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.receivables.models import CustomerPayment, ReceivableAccount, ReceivableSyncIssue
from apps.receivables.receipts import render_collection_receipt_bytes
from apps.receivables.serializers import (
    CustomerPaymentSerializer,
    ReceivableAccountDetailSerializer,
    ReceivableAccountSerializer,
    ReceivablePaymentCreateInputSerializer,
    ReceivablePaymentReverseInputSerializer,
)
from apps.receivables.services import (
    ReceivableError,
    ZERO,
    bogota_today,
    get_payment_means_options,
    register_payment,
    retry_pending_sync_issues,
    reverse_payment,
    sync_account_statuses_for_company,
    sync_receivable_for_invoice,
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


VALID_STATUSES = {c[0] for c in ReceivableAccount.STATUS_CHOICES}


def _parse_iso_date(raw: str, field_name: str) -> date | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ReceivableError(
            f"El parámetro '{field_name}' debe tener formato de fecha válido (AAAA-MM-DD).",
            code="invalid_date_filter",
            status_code=400,
        ) from exc


def _parse_uuid_param(raw: str, field_name: str) -> uuid.UUID | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return uuid.UUID(text)
    except ValueError as exc:
        raise ReceivableError(
            f"El parámetro '{field_name}' no es un identificador válido.",
            code="invalid_uuid_filter",
            status_code=400,
        ) from exc


def _parse_int_param(raw: str | None, field_name: str, *, default: int, min_val: int, max_val: int) -> int:
    text = str(raw or "").strip()
    if not text:
        return default
    try:
        val = int(text)
    except ValueError as exc:
        raise ReceivableError(
            f"El parámetro '{field_name}' debe ser un número entero.",
            code="invalid_pagination",
            status_code=400,
        ) from exc
    if val < min_val or val > max_val:
        raise ReceivableError(
            f"El parámetro '{field_name}' debe estar entre {min_val} y {max_val}.",
            code="invalid_pagination",
            status_code=400,
        )
    return val


class ReceivableSummaryView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        sync_account_statuses_for_company(company)
        today = bogota_today()
        soon = today + timedelta(days=7)

        try:
            date_from = _parse_iso_date(request.query_params.get("date_from") or "", "date_from")
            date_to = _parse_iso_date(request.query_params.get("date_to") or "", "date_to")
            if date_from and date_to and date_from > date_to:
                raise ReceivableError(
                    "El rango de fechas es inválido: 'date_from' no puede ser posterior a 'date_to'.",
                    code="invalid_date_range",
                    status_code=400,
                )
        except ReceivableError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)

        period_start = date_from or today.replace(day=1)
        period_end = date_to or today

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

        try:
            status_filter = str(request.query_params.get("status") or "").strip().lower()
            if status_filter and status_filter not in VALID_STATUSES:
                raise ReceivableError(
                    f"El estado '{status_filter}' no es válido.",
                    code="invalid_status_filter",
                    status_code=400,
                )
            customer_uuid = _parse_uuid_param(request.query_params.get("customer_id") or "", "customer_id")
            raw_location = str(request.query_params.get("location_id") or "").strip()
            location_id: int | None = None
            if raw_location:
                try:
                    location_id = int(raw_location)
                except ValueError as exc:
                    raise ReceivableError(
                        "El parámetro 'location_id' debe ser un identificador numérico de sede válido.",
                        code="invalid_location_filter",
                        status_code=400,
                    ) from exc
                if location_id < 1:
                    raise ReceivableError(
                        "El parámetro 'location_id' debe ser un identificador positivo válido.",
                        code="invalid_location_filter",
                        status_code=400,
                    )
            date_from = _parse_iso_date(request.query_params.get("date_from") or "", "date_from")
            date_to = _parse_iso_date(request.query_params.get("date_to") or "", "date_to")
            if date_from and date_to and date_from > date_to:
                raise ReceivableError(
                    "El rango de fechas es inválido: 'date_from' no puede ser posterior a 'date_to'.",
                    code="invalid_date_range",
                    status_code=400,
                )
            sort_key = str(request.query_params.get("sort") or "due_date").strip()
            if sort_key not in SORT_MAP:
                raise ReceivableError(
                    f"El criterio de ordenamiento '{sort_key}' no es válido.",
                    code="invalid_sort_filter",
                    status_code=400,
                )
            page = _parse_int_param(request.query_params.get("page"), "page", default=1, min_val=1, max_val=100000)
            page_size = _parse_int_param(request.query_params.get("page_size"), "page_size", default=20, min_val=1, max_val=100)
        except ReceivableError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)

        if status_filter:
            qs = qs.filter(status=status_filter)
        if customer_uuid:
            qs = qs.filter(customer_id=customer_uuid)
        if location_id is not None:
            qs = qs.filter(location_id=location_id)
        if date_from:
            qs = qs.filter(due_date__gte=date_from)
        if date_to:
            qs = qs.filter(due_date__lte=date_to)

        search = str(request.query_params.get("query") or "").strip()
        if search:
            qs = qs.filter(
                Q(source_number__icontains=search)
                | Q(customer_name__icontains=search)
                | Q(customer_dni__icontains=search)
            )

        qs = qs.order_by(SORT_MAP[sort_key], "-created_at")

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
            ReceivableAccount.objects.select_related("location", "customer", "invoice")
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
            ReceivableAccount.objects.select_related("location", "customer", "invoice")
            .prefetch_related("adjustments", "applications__payment")
            .filter(invoice_id=invoice_id, company=company, environment=company.environment)
            .first()
        )
        if not account:
            return Response({"has_receivable": False, "account": None})
        return Response({"has_receivable": True, "account": ReceivableAccountDetailSerializer(account).data})


class ReceivableByInvoiceSyncView(APIView):
    """Sincroniza de forma segura e idempotente una factura validada a crédito con cartera."""

    permission_classes = [IsAuthenticated]

    def post(self, request, invoice_id):
        from apps.invoicing.models import SalesInvoice

        company, _, _ = resolve_portal_company(request, allowed_roles=WRITE_ROLES)
        invoice = SalesInvoice.objects.filter(
            id=invoice_id, company=company, environment=company.environment
        ).first()
        if not invoice:
            return Response(
                {"detail": "Factura no encontrada en esta empresa y ambiente.", "code": "invoice_not_found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        outcome = sync_receivable_for_invoice(invoice, actor=request.user)
        account = outcome.account
        if account:
            from apps.invoicing.models import ElectronicNote
            from apps.pos.models import PosReturn
            from apps.receivables.services import (
                sync_electronic_note_to_receivable,
                sync_pos_return_to_receivable,
            )

            for note in ElectronicNote.objects.filter(
                company=company,
                environment=company.environment,
                source_invoice=invoice,
                status=ElectronicNote.STATUS_VALIDATED,
            ):
                sync_electronic_note_to_receivable(note, actor=request.user, record_pending=False)
            for ret in PosReturn.objects.filter(
                company=company,
                environment=company.environment,
                original_sale__sales_invoice=invoice,
                electronic_note__isnull=True,
                fiscal_status="accepted",
            ):
                sync_pos_return_to_receivable(ret, actor=request.user, record_pending=False)
            account = (
                ReceivableAccount.objects.select_related("location", "customer", "invoice")
                .prefetch_related("adjustments", "applications__payment")
                .get(pk=account.pk)
            )
        has_receivable = bool(account)
        return Response(
            {
                "has_receivable": has_receivable,
                "outcome": outcome.status,
                "detail": outcome.reason,
                "account": ReceivableAccountDetailSerializer(account).data if has_receivable else None,
            }
        )


class ReceivablePaymentCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, account_id):
        company, _, _ = resolve_portal_company(request, allowed_roles=WRITE_ROLES)
        ser = ReceivablePaymentCreateInputSerializer(data=request.data)
        if not ser.is_valid():
            return Response(
                {"detail": "Datos de abono inválidos.", "code": "validation_error", "errors": ser.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )
        vd = ser.validated_data
        header_idem = str(request.headers.get("Idempotency-Key") or "").strip()
        body_idem = str(vd.get("idempotency_key") or "").strip()
        if header_idem and body_idem and header_idem != body_idem:
            return Response(
                {
                    "detail": "La clave de idempotencia del encabezado y del cuerpo no coinciden.",
                    "code": "idempotency_key_mismatch",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        idem = header_idem or body_idem
        try:
            payment, account, created = register_payment(
                company=company,
                account_id=account_id,
                amount_raw=vd["amount"],
                payment_date_raw=vd.get("payment_date") or bogota_today(),
                means_payment_id=vd.get("means_payment_id", 10),
                reference=vd.get("reference", ""),
                notes=vd.get("notes", ""),
                idempotency_key=idem,
                collection_shift_id=vd.get("collection_shift_id"),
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
        ser = ReceivablePaymentReverseInputSerializer(data=request.data)
        if not ser.is_valid():
            return Response(
                {"detail": "Indica un motivo válido para reversar el pago (mínimo 4 caracteres).", "code": "validation_error", "errors": ser.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            payment, account, rev = reverse_payment(
                company=company,
                payment_id=payment_id,
                reason=ser.validated_data["reason"],
                reversal_shift_id=ser.validated_data.get("reversal_shift_id"),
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


class ReceivableSyncIssuesView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request, allowed_roles=REVERSE_ROLES)
        rows = ReceivableSyncIssue.objects.filter(
            company=company, environment=company.environment, status=ReceivableSyncIssue.STATUS_PENDING
        )[:100]
        return Response(
            {
                "count": rows.count(),
                "results": [
                    {
                        "id": str(r.id),
                        "event_type": r.event_type,
                        "source_key": r.source_key,
                        "source_number": r.source_number,
                        "error_message": r.error_message,
                        "attempts": r.attempts,
                        "updated_at": r.updated_at.isoformat(),
                    }
                    for r in rows
                ],
            }
        )


class ReceivableSyncIssuesRetryView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _, _ = resolve_portal_company(request, allowed_roles=REVERSE_ROLES)
        result = retry_pending_sync_issues(company=company, environment=company.environment, actor=request.user)
        return Response(result)
