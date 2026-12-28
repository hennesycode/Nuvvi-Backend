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

from .models import InvoiceEmissionAttempt, InvoiceFiscalPreparation, SalesInvoice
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
        simulated_ids = InvoiceEmissionAttempt.objects.filter(simulated=True).values("invoice_id")
        simulated = validated.filter(id__in=simulated_ids)
        real = validated.exclude(id__in=simulated_ids)
        return Response(
            {
                "billed_today": format(
                    real.filter(issued_at__date=today).aggregate(total=Sum("total"))["total"]
                    or Decimal("0"),
                    ".2f",
                ),
                "billed_month": format(
                    real.filter(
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
                "real_validated": real.count(),
                "simulated_validated": simulated.count(),
                "simulated_total": format(
                    simulated.aggregate(total=Sum("total"))["total"] or Decimal("0"), ".2f"
                ),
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
            if exc.code in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=invoice.company, document_type="Factura electrónica"),
                    status=exc.status_code,
                )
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
            if exc.code in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Factura electrónica"),
                    status=exc.status_code,
                )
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
                "real_emission_enabled": bool(
                    getattr(settings, "MATIAS_INVOICE_EMISSION_ENABLED", False)
                    and (company.environment != "production" or getattr(settings, "MATIAS_PRODUCTION_EMISSION_ENABLED", False))
                ),
                "sandbox_emission_enabled": bool(
                    company.environment != "production"
                    and (
                        getattr(settings, "MATIAS_INVOICE_EMISSION_ENABLED", False)
                        or getattr(settings, "MATIAS_SANDBOX_EMISSION_ENABLED", False)
                    )
                ),
                "production_emission_enabled": bool(
                    company.environment == "production"
                    and getattr(settings, "MATIAS_INVOICE_EMISSION_ENABLED", False)
                    and getattr(settings, "MATIAS_PRODUCTION_EMISSION_ENABLED", False)
                ),
                "document_auto_recovery": bool(getattr(settings, "INVOICE_DOCUMENT_AUTO_RECOVERY", False)),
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
            if exc.code in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Factura electrónica"),
                    status=exc.status_code,
                )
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


# ---------------------------------------------------------------------------
# Fase 04.5 — Gestión documental, marca blanca y correo
# ---------------------------------------------------------------------------
import hashlib
import re
from urllib.parse import urlencode

from django.http import HttpResponse
from rest_framework.permissions import AllowAny

from .branding import (
    assign_template,
    available_templates,
    customize_template,
    get_branding,
    membership_summary,
    preview_branding,
    save_branding,
    serialize_visual_config,
    sync_company_logo,
    template_preview,
    upload_branding_logo,
)
from .document_storage import get_document_storage
from .documents import (
    DocumentError,
    document_availability,
    read_document_token,
    sign_document_token,
)
from .models import EmailBrandingConfig, InvoiceDocument, InvoiceVisualConfig
from .notifications import create_delivery, normalize_recipients, serialize_deliveries, serialize_delivery


def _require_staff(request):
    if not (request.user and request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser)):
        raise PermissionDenied("Solo administradores de la plataforma pueden realizar esta acción.")


def _environment(value):
    return "production" if value == "production" else "sandbox"


def _document_payload(document):
    token = sign_document_token(document)
    query = urlencode({"token": token})
    return {
        "id": str(document.pk),
        "document_type": document.document_type,
        "document_type_label": document.get_document_type_display(),
        "source": document.source,
        "name": document.name,
        "mime_type": document.mime_type,
        "size_bytes": document.size_bytes,
        "sha256": document.sha256,
        "status": document.status,
        "version": document.version,
        "integrity_status": document.integrity_status,
        "retrieved_at": document.retrieved_at,
        "verified_at": document.verified_at,
        "signed_path": f"/invoicing/documents/{document.pk}/file/?{query}",
    }


def _invoice_activity(invoice):
    events = []
    for attempt in invoice.emission_attempts.all():
        events.append({
            "type": "emission",
            "status": attempt.status,
            "label": attempt.get_status_display(),
            "detail": attempt.message,
            "at": attempt.created_at,
        })
    for document in invoice.documents.all():
        events.append({
            "type": "document",
            "status": document.status,
            "label": f"{document.get_document_type_display()} v{document.version}",
            "detail": document.error,
            "at": document.retrieved_at or document.created_at,
        })
    for delivery in invoice.email_deliveries.all():
        events.append({
            "type": "email",
            "status": delivery.status,
            "label": f"Correo intento {delivery.attempt}",
            "detail": delivery.result or delivery.error,
            "at": delivery.created_at,
        })
    events.sort(key=lambda item: item["at"] or timezone.now(), reverse=True)
    return events


class InvoiceDetailView(InvoicePortalMixin, APIView):
    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request, invoice_id):
        company = self.portal()[0]
        invoice = get_object_or_404(SalesInvoice, company=company, pk=invoice_id)
        payload = SalesInvoiceSerializer(invoice).data
        attempt = invoice.emission_attempts.order_by("-attempt_number").first()
        if not payload.get("cufe") and attempt and isinstance(attempt.response_summary, dict):
            payload["cufe"] = str(attempt.response_summary.get("XmlDocumentKey") or "")
        payload["documents"] = document_availability(invoice)
        payload["deliveries"] = serialize_deliveries(invoice)
        payload["activity"] = _invoice_activity(invoice)
        from .notes import invoice_adjustment_summary

        payload["commercial_summary"] = invoice_adjustment_summary(invoice)
        payload["related_notes"] = [
            {
                "id": str(n.pk),
                "note_type": n.note_type,
                "note_type_label": n.get_note_type_display(),
                "adjustment_kind": n.adjustment_kind,
                "display_number": n.display_number,
                "fiscal_number": n.fiscal_number,
                "correction_code": n.correction_code,
                "correction_name": n.correction_name,
                "total": str(n.total),
                "status": n.status,
                "cude": n.cude,
                "validated_at": n.validated_at,
                "created_at": n.created_at,
            }
            for n in invoice.electronic_notes.order_by("-created_at")
        ]
        payload["attempt"] = {
            "id": str(attempt.pk),
            "status": attempt.status,
            "attempt_number": attempt.attempt_number,
            "simulated": attempt.simulated,
            "message": attempt.message,
            "dian_status_code": attempt.dian_status_code,
        } if attempt else None
        return Response(payload)


class InvoiceDocumentsView(InvoicePortalMixin, APIView):
    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request, invoice_id):
        company = self.portal()[0]
        invoice = get_object_or_404(SalesInvoice, company=company, pk=invoice_id)
        documents = invoice.documents.order_by("document_type", "-version")
        return Response({
            "invoice_id": str(invoice.pk),
            "status": invoice.status,
            "environment": invoice.environment,
            "availability": document_availability(invoice),
            "documents": [_document_payload(item) for item in documents],
        })


class InvoiceDocumentRecoverView(InvoicePortalMixin, APIView):
    @extend_schema(request=None, responses={202: OpenApiTypes.OBJECT})
    def post(self, request, invoice_id):
        company, _, _ = resolve_portal_company(
            request,
            allowed_roles=INVOICE_WRITE_ROLES,
            require_explicit=True,
            denied_message="Tu rol no puede recuperar documentos.",
        )
        invoice = get_object_or_404(SalesInvoice, company=company, pk=invoice_id)
        regenerate = str(request.data.get("regenerate") if hasattr(request.data, "get") else "").lower() in ("1", "true", "yes")
        from .tasks import recover_invoice_documents_task

        transaction.on_commit(lambda: recover_invoice_documents_task.delay(str(invoice.pk), regenerate))
        return Response({"status": "queued", "regenerate": regenerate, "message": "Recuperación de documentos en curso."}, status=202)


class InvoiceDocumentFileView(APIView):
    permission_classes = [AllowAny]

    @extend_schema(responses={200: OpenApiTypes.BINARY})
    def get(self, request, document_id):
        token = request.query_params.get("token")
        if token:
            signed_id = read_document_token(token)
            if str(signed_id) != str(document_id):
                raise PermissionDenied("El enlace no corresponde al documento solicitado.")
            document = get_object_or_404(InvoiceDocument, pk=document_id)
        else:
            if not (request.user and request.user.is_authenticated):
                raise PermissionDenied("Se requiere autenticación o un enlace firmado.")
            document = get_object_or_404(InvoiceDocument, pk=document_id)
            company = resolve_portal_company(request, require_explicit=True)[0]
            if document.company_id != company.id:
                raise PermissionDenied("El documento no pertenece a la empresa activa.")
        if document.status != InvoiceDocument.STATUS_AVAILABLE or not document.storage_key:
            raise DocumentError("El documento no está disponible.", code="document_not_available", status_code=404)
        try:
            content = get_document_storage().get(document.storage_key)
        except Exception as exc:  # noqa: BLE001
            raise DocumentError("No se pudo leer el documento.", code="document_read_failed", status_code=502) from exc
        if document.sha256 and request.query_params.get("verify") in ("1", "true", "yes"):
            if hashlib.sha256(content).hexdigest() != document.sha256:
                raise DocumentError("La integridad del documento no coincide.", code="document_integrity_failed", status_code=502)
        disposition = "inline" if request.query_params.get("inline") in ("1", "true", "yes") else "attachment"
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", document.name or f"documento-{document.pk}.bin")
        response = HttpResponse(content, content_type=document.mime_type or "application/octet-stream")
        response["Content-Disposition"] = f'{disposition}; filename="{safe_name}"'
        response["X-Content-Type-Options"] = "nosniff"
        response["X-Document-SHA256"] = document.sha256
        response["Cache-Control"] = "private, no-store"
        return response


class InvoiceEmailSendView(InvoicePortalMixin, APIView):
    @extend_schema(request=None, responses={202: OpenApiTypes.OBJECT})
    def post(self, request, invoice_id):
        company, _, _ = resolve_portal_company(
            request,
            allowed_roles=INVOICE_WRITE_ROLES,
            require_explicit=True,
            denied_message="Tu rol no puede enviar facturas por correo.",
        )
        invoice = get_object_or_404(SalesInvoice, company=company, pk=invoice_id)
        recipients = normalize_recipients(request.data.get("email") or request.data.get("emails"))
        force = bool(request.data.get("resend"))
        delivery, created = create_delivery(invoice, recipients, actor=request.user, force=force)
        if created:
            from .tasks import send_invoice_email_task

            transaction.on_commit(lambda: send_invoice_email_task.delay(str(delivery.pk)))
        return Response({"delivery": serialize_delivery(delivery), "created": created}, status=202)


class InvoiceDeliveriesView(InvoicePortalMixin, APIView):
    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request, invoice_id):
        company = self.portal()[0]
        invoice = get_object_or_404(SalesInvoice, company=company, pk=invoice_id)
        return Response({"results": serialize_deliveries(invoice)})


class InvoiceMembershipView(InvoicePortalMixin, APIView):
    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        company = self.portal()[0]
        from apps.companies.models import CompanyProviderLink

        link = CompanyProviderLink.objects.filter(
            company=company,
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            environment=company.environment,
        ).exclude(matias_client_uuid="").first()
        # Aislamiento estricto por empresa: nunca consultar la membresía global de la Casa de Software
        # cuando una empresa cliente no tiene client_uuid propio.
        is_platform = bool(getattr(company, "is_platform_issuer", False))
        if not is_platform and not link:
            return Response({
                "environment": company.environment,
                "company_id": str(company.id),
                "company_name": company.legal_name,
                "available": False,
                "summary": {},
                "error": "La empresa aún no tiene vínculo activo con el proveedor de facturación.",
                "code": "matias_link_missing",
            })
        try:
            data = membership_summary(company.environment, link.matias_client_uuid if link else "")
        except DocumentError as exc:
            return Response({
                "available": False,
                "summary": {},
                "company_id": str(company.id),
                "company_name": company.legal_name,
                "error": str(exc),
                "code": exc.code,
            }, status=exc.status_code)
        return Response({
            "environment": company.environment,
            "company_id": str(company.id),
            "company_name": company.legal_name,
            **data,
        })


class EmailBrandingView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        _require_staff(request)
        environment = _environment(request.query_params.get("environment"))
        email_type = request.query_params.get("type") or EmailBrandingConfig.TYPE_INVOICE
        try:
            record, remote = get_branding(environment, email_type)
        except DocumentError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response({**serialize_branding_safe(record), "remote_synced": remote})

    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT})
    def put(self, request):
        _require_staff(request)
        environment = _environment(request.data.get("environment"))
        email_type = request.data.get("type") or EmailBrandingConfig.TYPE_INVOICE
        try:
            record = save_branding(environment, email_type, request.data, actor=request.user)
        except DocumentError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(serialize_branding_safe(record))


class EmailBrandingPreviewView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT})
    def post(self, request):
        _require_staff(request)
        environment = _environment(request.data.get("environment"))
        email_type = request.data.get("type") or EmailBrandingConfig.TYPE_INVOICE
        try:
            rendered = preview_branding(environment, email_type, request.data)
        except DocumentError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response({"preview": rendered})


class EmailBrandingLogoView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT})
    def post(self, request):
        _require_staff(request)
        environment = _environment(request.data.get("environment"))
        email_type = request.data.get("type") or EmailBrandingConfig.TYPE_INVOICE
        uploaded = request.FILES.get("logo")
        if not uploaded:
            raise ValidationError({"detail": "Adjunta un archivo de logo."})
        try:
            record = upload_branding_logo(
                environment,
                email_type,
                filename=uploaded.name or "logo.png",
                content=uploaded.read(),
                content_type=uploaded.content_type or "application/octet-stream",
                actor=request.user,
            )
        except DocumentError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(serialize_branding_safe(record))


class PlatformTemplatesView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        _require_staff(request)
        environment = _environment(request.query_params.get("environment"))
        try:
            templates = available_templates(environment, request.query_params.get("client_uuid") or "")
        except DocumentError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response({"templates": templates})


class PlatformTemplateAssignView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT})
    def post(self, request):
        _require_staff(request)
        from apps.companies.models import Company

        company = get_object_or_404(Company, pk=request.data.get("company_id"))
        try:
            config = assign_template(
                company,
                template_uuid=str(request.data.get("template_uuid") or ""),
                is_default=bool(request.data.get("is_default", True)),
                custom_config=request.data.get("custom_config"),
                actor=request.user,
            )
        except DocumentError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response({"template_id": config.template_id, "synced_at": config.synced_at})


class CompanyVisualConfigView(InvoicePortalMixin, APIView):
    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        company = self.portal()[0]
        return Response(serialize_visual_config(company))

    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT})
    def put(self, request):
        company, _, _ = resolve_portal_company(
            request,
            allowed_roles={TenantUser.Role.OWNER, TenantUser.Role.ADMIN},
            require_explicit=True,
            denied_message="Solo propietarios o administradores pueden cambiar la apariencia.",
        )
        colors = request.data.get("colors") if isinstance(request.data.get("colors"), dict) else {}
        clean_colors = {}
        for key in ("primary_color", "secondary_color", "border_color"):
            value = str(colors.get(key) or "").strip()
            if value and not (value.startswith("#") and len(value) in (4, 7)):
                raise ValidationError({"detail": f"Color inválido: {key}."})
            if value:
                clean_colors[key] = value
        config, _ = InvoiceVisualConfig.objects.get_or_create(company=company, environment=company.environment)
        if "logo_url" in request.data:
            logo_url = str(request.data.get("logo_url") or "").strip()
            if logo_url and not logo_url.startswith("https://"):
                raise ValidationError({"detail": "El logo debe usar HTTPS."})
            config.logo_url = logo_url
        if "logo_asset_id" in request.data:
            asset_id = request.data.get("logo_asset_id")
            if asset_id:
                from apps.media.models import MediaAsset

                asset = MediaAsset.objects.filter(
                    pk=asset_id, company=company, module=MediaAsset.Module.LOGOS
                ).first()
                if not asset:
                    raise ValidationError({"detail": "El logo indicado no pertenece a la empresa."})
                config.logo_asset = asset
                config.logo_storage_key = asset.object_key or ""
            else:
                config.logo_asset = None
        config.template_name = str(request.data.get("template_name") or config.template_name)[:160]
        config.colors = clean_colors
        config.updated_by = request.user
        config.save()
        return Response(serialize_visual_config(company))


def serialize_branding_safe(record):
    return {
        "environment": record.environment,
        "email_type": record.email_type,
        "configuration": record.configuration,
        "logo_url": record.logo_url,
        "logo_asset_id": record.logo_asset_id,
        "is_active": record.is_active,
        "last_synced_at": record.last_synced_at,
        "last_error": record.last_error,
        "updated_at": record.updated_at,
    }


class CompanyTemplatesView(InvoicePortalMixin, APIView):
    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        company, _, _ = resolve_portal_company(
            request,
            allowed_roles={TenantUser.Role.OWNER, TenantUser.Role.ADMIN},
            require_explicit=True,
            denied_message="Solo propietarios o administradores pueden ver las plantillas.",
        )
        from apps.companies.models import CompanyProviderLink

        link = CompanyProviderLink.objects.filter(
            company=company,
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            environment=company.environment,
        ).exclude(matias_client_uuid="").first()
        try:
            templates = available_templates(company.environment, link.matias_client_uuid if link else "")
        except DocumentError as exc:
            return Response({"templates": [], "detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response({"templates": templates})


class CompanyTemplateAssignView(InvoicePortalMixin, APIView):
    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT})
    def post(self, request):
        company, _, _ = resolve_portal_company(
            request,
            allowed_roles={TenantUser.Role.OWNER, TenantUser.Role.ADMIN},
            require_explicit=True,
            denied_message="Solo propietarios o administradores pueden asignar plantillas.",
        )
        try:
            config = assign_template(
                company,
                template_uuid=str(request.data.get("template_uuid") or ""),
                is_default=True,
                actor=request.user,
            )
        except DocumentError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(serialize_visual_config(company))


class CompanyLogoSyncView(InvoicePortalMixin, APIView):
    @extend_schema(request=None, responses={200: OpenApiTypes.OBJECT})
    def post(self, request):
        company, _, _ = resolve_portal_company(
            request,
            allowed_roles={TenantUser.Role.OWNER, TenantUser.Role.ADMIN},
            require_explicit=True,
            denied_message="Solo propietarios o administradores pueden sincronizar el logo.",
        )
        try:
            _config, result = sync_company_logo(
                company,
                asset_id=request.data.get("asset_id") or None,
                actor=request.user,
                force=bool(request.data.get("force")),
            )
        except DocumentError as exc:
            return Response(
                {"detail": str(exc), "code": exc.code, "sync": serialize_visual_config(company)["logo_sync"]},
                status=exc.status_code,
            )
        return Response({"sync": serialize_visual_config(company)["logo_sync"], "result": result})


class CompanyTemplatePreviewView(InvoicePortalMixin, APIView):
    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request, template_id):
        company, _, _ = resolve_portal_company(
            request,
            allowed_roles={TenantUser.Role.OWNER, TenantUser.Role.ADMIN},
            require_explicit=True,
            denied_message="Solo propietarios o administradores pueden previsualizar plantillas.",
        )
        try:
            preview = template_preview(company, template_id)
        except DocumentError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response({"preview": preview})
