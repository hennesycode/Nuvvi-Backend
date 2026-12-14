from datetime import date
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from rest_framework import status, viewsets
from rest_framework.exceptions import PermissionDenied, Throttled, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.dian.acquirer import lookup_acquirer
from apps.tenants.models import TenantUser
from apps.tenants.portal_access import resolve_portal_company

from .models import InvoiceFiscalPreparation, SalesInvoice
from .serializers import (
    InvoiceDraftInputSerializer,
    InvoicePrepareInputSerializer,
    SalesInvoiceSerializer,
    save_draft,
)
from .fiscal import FiscalError, fetch_resolutions, latest_preparation, prepare_invoice
from .emission import EmissionError, confirm_inventory, process_attempt, reconcile_attempt, start_emission

INVOICE_WRITE_ROLES = {
    TenantUser.Role.OWNER,
    TenantUser.Role.ADMIN,
    TenantUser.Role.ACCOUNTANT,
    TenantUser.Role.SELLER,
}


class InvoicePagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class InvoicePortalMixin:
    permission_classes = [IsAuthenticated]

    def portal(self):
        return resolve_portal_company(self.request, require_explicit=True)


class SalesInvoiceViewSet(InvoicePortalMixin, viewsets.ModelViewSet):
    serializer_class = SalesInvoiceSerializer
    pagination_class = InvoicePagination
    http_method_names = ["get", "post", "put", "delete", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return SalesInvoice.objects.none()
        qs = SalesInvoice.objects.filter(company=self.portal()[0]).prefetch_related("lines__taxes", "payments")
        status_value = (self.request.query_params.get("status") or "").strip()
        status_group = (self.request.query_params.get("status_group") or "").strip()
        if status_value:
            if status_value not in dict(SalesInvoice.STATUSES):
                raise ValidationError({"status": "Estado inválido."})
            qs = qs.filter(status=status_value)
        elif status_group == "drafts":
            qs = qs.filter(status=SalesInvoice.STATUS_DRAFT)
        elif status_group == "sales":
            qs = qs.exclude(status=SalesInvoice.STATUS_DRAFT)
        search = (self.request.query_params.get("search") or "").strip()
        if search:
            qs = qs.filter(
                Q(customer_name__icontains=search)
                | Q(customer_dni__icontains=search)
                | Q(number__icontains=search)
                | Q(prefix__icontains=search)
            )
        for param, lookup in (("date_from", "created_at__date__gte"), ("date_to", "created_at__date__lte")):
            value = self.request.query_params.get(param)
            if value:
                try:
                    parsed = date.fromisoformat(value)
                except ValueError:
                    raise ValidationError({param: "Fecha inválida; usa AAAA-MM-DD."})
                qs = qs.filter(**{lookup: parsed})
        return qs

    def _write_context(self):
        company, _, role = resolve_portal_company(
            self.request,
            allowed_roles=INVOICE_WRITE_ROLES,
            require_explicit=True,
            denied_message="Tu rol no puede preparar facturas.",
        )
        return {"request": self.request, "company": company, "role_label": role}

    @extend_schema(request=InvoiceDraftInputSerializer, responses={201: SalesInvoiceSerializer})
    def create(self, request, *args, **kwargs):
        serializer = InvoiceDraftInputSerializer(data=request.data, context=self._write_context())
        serializer.is_valid(raise_exception=True)
        invoice, created = save_draft(serializer, actor=request.user)
        output = SalesInvoiceSerializer(invoice)
        return Response(output.data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    @extend_schema(request=InvoiceDraftInputSerializer, responses={200: SalesInvoiceSerializer})
    def update(self, request, *args, **kwargs):
        invoice = self.get_object()
        serializer = InvoiceDraftInputSerializer(data=request.data, context=self._write_context())
        serializer.is_valid(raise_exception=True)
        invoice, _ = save_draft(serializer, instance=invoice, actor=request.user)
        return Response(SalesInvoiceSerializer(invoice).data)

    def partial_update(self, request, *args, **kwargs):
        raise ValidationError({"detail": "Usa PUT para guardar el borrador completo."})

    def destroy(self, request, *args, **kwargs):
        invoice = self.get_object()
        if invoice.status != SalesInvoice.STATUS_DRAFT:
            raise ValidationError({"detail": "Solo se pueden eliminar borradores."})
        company, _, role = resolve_portal_company(
            request,
            allowed_roles=INVOICE_WRITE_ROLES,
            require_explicit=True,
            denied_message="Tu rol no puede eliminar borradores.",
        )
        if invoice.company_id != company.id:
            raise PermissionDenied("No autorizado.")
        invoice.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class InvoiceSummaryView(InvoicePortalMixin, APIView):
    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        company = self.portal()[0]
        today = timezone.localdate()
        qs = SalesInvoice.objects.filter(company=company)
        validated = qs.filter(status=SalesInvoice.STATUS_VALIDATED)
        return Response(
            {
                "billed_today": format(
                    validated.filter(issued_at__date=today).aggregate(total=Sum("total"))["total"]
                    or Decimal("0"),
                    ".2f",
                ),
                "billed_month": format(
                    validated.filter(
                        issued_at__year=today.year, issued_at__month=today.month
                    ).aggregate(total=Sum("total"))["total"]
                    or Decimal("0"),
                    ".2f",
                ),
                "drafts": qs.filter(status=SalesInvoice.STATUS_DRAFT).count(),
                "pending": qs.filter(
                    status__in=[
                        SalesInvoice.STATUS_PREPARED,
                        SalesInvoice.STATUS_SENDING,
                        SalesInvoice.STATUS_PENDING,
                    ]
                ).count(),
                "rejected": qs.filter(status=SalesInvoice.STATUS_REJECTED).count(),
                "validated_total": validated.count(),
                "currency": "COP",
                "generated_at": timezone.now().isoformat(),
            }
        )


class AcquirerLookupView(InvoicePortalMixin, APIView):
    @extend_schema(
        parameters=[
            OpenApiParameter("identity_document_id", OpenApiTypes.STR, OpenApiParameter.QUERY, required=True),
            OpenApiParameter("identification_number", OpenApiTypes.STR, OpenApiParameter.QUERY, required=True),
            OpenApiParameter("company_id", OpenApiTypes.UUID, OpenApiParameter.QUERY),
        ],
        responses={200: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        company, _, _ = resolve_portal_company(
            request,
            allowed_roles=INVOICE_WRITE_ROLES,
            require_explicit=True,
            denied_message="Tu rol no puede preparar facturas.",
        )
        identity_document_id = (request.query_params.get("identity_document_id") or "").strip()
        identification_number = (request.query_params.get("identification_number") or "").strip()
        if not identity_document_id or not identification_number:
            raise ValidationError(
                {
                    "identity_document_id": "Selecciona el tipo de identificación.",
                    "identification_number": "Ingresa el número de identificación.",
                }
            )
        key = f"acquirer:{company.pk}:{request.user.pk}"
        try:
            current = cache.get(key, 0)
            if current >= 30:
                raise Throttled(detail="Demasiadas consultas de adquiriente. Espera unos minutos.")
            cache.set(key, current + 1, timeout=900)
        except Throttled:
            raise
        except Exception:
            pass
        result = lookup_acquirer(
            company=company,
            identity_document_id=identity_document_id,
            identification_number=identification_number,
            request=request,
        )
        return Response(result)

class NumberingRangeView(InvoicePortalMixin, APIView):
    @extend_schema(
        parameters=[OpenApiParameter("sync", OpenApiTypes.INT, OpenApiParameter.QUERY)],
        responses={200: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        company = self.portal()[0]
        sync = (request.query_params.get("sync") or "").lower() in ("1", "true", "yes")
        return Response(fetch_resolutions(company, sync=sync))


class InvoicePrepareView(InvoicePortalMixin, APIView):
    @extend_schema(request=InvoicePrepareInputSerializer, responses={200: OpenApiTypes.OBJECT})
    def post(self, request, invoice_id):
        company, _, _ = resolve_portal_company(
            request,
            allowed_roles=INVOICE_WRITE_ROLES,
            require_explicit=True,
            denied_message="Tu rol no puede preparar facturas.",
        )
        invoice = get_object_or_404(SalesInvoice, company=company, pk=invoice_id)
        serializer = InvoicePrepareInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            result = prepare_invoice(
                invoice,
                resolution_id=serializer.validated_data["resolution_id"],
                graphic_representation=serializer.validated_data["graphic_representation"],
                send_email=serializer.validated_data["send_email"],
                user=request.user,
                request=request,
            )
        except FiscalError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(result)


class InvoicePreparationView(InvoicePortalMixin, APIView):
    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request, invoice_id):
        company = self.portal()[0]
        invoice = get_object_or_404(SalesInvoice, company=company, pk=invoice_id)
        preparation = latest_preparation(invoice)
        if not preparation:
            return Response({"prepared": False, "invoice_version": invoice.version})
        return Response(
            {
                "prepared": True,
                "preparation_id": str(preparation.pk),
                "document_uuid": str(preparation.document_uuid),
                "payload_hash": preparation.payload_hash,
                "invoice_version": preparation.invoice_version,
                "resolution_number": preparation.resolution_number,
                "prefix": preparation.prefix,
                "checks": preparation.checks,
                "warnings": preparation.warnings,
                "totals": preparation.totals,
                "payload": preparation.payload,
                "created_at": preparation.created_at,
                "stale": preparation.invoice_version != invoice.version,
            }
        )

class InvoiceIssueView(InvoicePortalMixin, APIView):
    @extend_schema(request=None, responses={202: OpenApiTypes.OBJECT})
    def post(self, request, invoice_id):
        company, _, _ = resolve_portal_company(
            request,
            allowed_roles=INVOICE_WRITE_ROLES,
            require_explicit=True,
            denied_message="Tu rol no puede emitir facturas.",
        )
        invoice = get_object_or_404(SalesInvoice, company=company, pk=invoice_id)
        preparation = latest_preparation(invoice)
        if not preparation:
            raise ValidationError({"detail": "Prepara la factura antes de emitir."})
        simulate = bool(request.data.get("simulate")) if hasattr(request.data, "get") else False
        scenario = str(request.data.get("simulation_scenario") or "success") if hasattr(request.data, "get") else "success"
        try:
            attempt = start_emission(
                invoice,
                preparation,
                actor=request.user,
                simulate=simulate,
                simulation_scenario=scenario,
            )
        except EmissionError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        from .tasks import process_emission_attempt as process_task

        transaction.on_commit(lambda: process_task.delay(str(attempt.pk)))
        return Response(
            {
                "attempt_id": str(attempt.pk),
                "status": "queued",
                "attempt_number": attempt.attempt_number,
                "invoice_status": SalesInvoice.objects.get(pk=invoice.pk).status,
                "simulated": attempt.simulated,
            },
            status=202,
        )


class EmissionConfigView(InvoicePortalMixin, APIView):
    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        company = self.portal()[0]
        return Response(
            {
                "environment": company.environment,
                "simulator_enabled": bool(getattr(settings, "INVOICE_EMISSION_SIMULATOR_ENABLED", False) and company.environment == "sandbox"),
                "real_emission_enabled": bool(getattr(settings, "MATIAS_INVOICE_EMISSION_ENABLED", False)),
            }
        )


class InvoiceEmissionView(InvoicePortalMixin, APIView):
    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request, invoice_id):
        company = self.portal()[0]
        invoice = get_object_or_404(SalesInvoice, company=company, pk=invoice_id)
        attempt = invoice.emission_attempts.order_by("-attempt_number").first()
        return Response(
            {
                "invoice_status": invoice.status,
                "fiscal_number": invoice.fiscal_number,
                "cufe": invoice.cufe,
                "inventory_state": invoice.inventory_state,
                "quota_state": invoice.quota_state,
                "last_error": invoice.last_error,
                "rejection_reason": invoice.rejection_reason,
                "validated_at": invoice.validated_at,
                "attempt": {
                    "id": str(attempt.pk),
                    "status": attempt.status,
                    "attempt_number": attempt.attempt_number,
                    "http_status": attempt.http_status,
                    "provider_code": attempt.provider_code,
                    "is_valid": attempt.is_valid,
                    "dian_status_code": attempt.dian_status_code,
                    "message": attempt.message,
                    "matias_uuid": attempt.matias_uuid,
                    "fiscal_number": attempt.fiscal_number,
                    "simulated": attempt.simulated,
                    "simulation_scenario": attempt.simulation_scenario,
                } if attempt else None,
            }
        )


class InvoiceReconcileView(InvoicePortalMixin, APIView):
    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT})
    def post(self, request, invoice_id):
        company, _, _ = resolve_portal_company(
            request,
            allowed_roles=INVOICE_WRITE_ROLES,
            require_explicit=True,
            denied_message="Tu rol no puede conciliar facturas.",
        )
        invoice = get_object_or_404(SalesInvoice, company=company, pk=invoice_id)
        attempt = invoice.emission_attempts.order_by("-attempt_number").first()
        if not attempt:
            raise ValidationError({"detail": "No hay un intento de emisión para conciliar."})
        try:
            attempt = reconcile_attempt(attempt.pk, actor=request.user)
        except EmissionError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        invoice.refresh_from_db()
        return Response({"attempt_status": attempt.status, "invoice_status": invoice.status, "last_error": invoice.last_error})


class InvoiceInventoryReconfirmView(InvoicePortalMixin, APIView):
    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT})
    def post(self, request, invoice_id):
        company, _, _ = resolve_portal_company(
            request,
            allowed_roles=INVOICE_WRITE_ROLES,
            require_explicit=True,
            denied_message="Tu rol no puede confirmar inventario.",
        )
        invoice = get_object_or_404(SalesInvoice, company=company, pk=invoice_id)
        if invoice.status != SalesInvoice.STATUS_VALIDATED:
            raise ValidationError({"detail": "Solo se confirma inventario de facturas validadas."})
        try:
            invoice = confirm_inventory(invoice, actor=request.user)
        except Exception as exc:
            SalesInvoice.objects.filter(pk=invoice.pk).update(
                inventory_state="pending", last_error=f"Inventario pendiente: {exc}", updated_at=timezone.now()
            )
            return Response({"detail": "No se pudo confirmar el inventario.", "error": str(exc)[:300]}, status=409)
        return Response({"inventory_state": invoice.inventory_state, "movement": invoice.inventory_movement_id})
