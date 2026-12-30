"""Vistas y serializers REST para Notas Crédito y Notas Débito electrónicas."""
from __future__ import annotations

from decimal import Decimal

from django.db.models import Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers, status, viewsets
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.tenants.portal_access import resolve_portal_company

from .document_storage import get_document_storage
from .documents import DocumentError
from .fiscal import FiscalError
from .models import (
    ElectronicNote,
    ElectronicNoteDocument,
    ElectronicNoteEmailDelivery,
    ElectronicNoteLine,
    SalesInvoice,
)
from .notes import (
    NoteError,
    get_note_catalogs,
    invoice_adjustment_summary,
    save_note_draft,
)
from .notes_documents import (
    note_document_availability,
    read_note_document_token,
    recover_note_documents,
    send_note_email,
    sign_note_document_token,
)
from .notes_emission import confirm_note_inventory, reconcile_note_attempt, start_note_emission
from .views import INVOICE_WRITE_ROLES, InvoicePagination, InvoicePortalMixin


class ElectronicNoteLineSerializer(serializers.ModelSerializer):
    taxes = serializers.SerializerMethodField()

    class Meta:
        model = ElectronicNoteLine
        fields = [
            "id",
            "source_line_id",
            "position",
            "variant_id",
            "product_id",
            "product_name",
            "variant_sku",
            "description",
            "unit_id",
            "unit_code",
            "unit_name",
            "quantity",
            "unit_price",
            "net_unit_price",
            "price_includes_tax",
            "discount_type",
            "discount_value",
            "discount_amount",
            "subtotal",
            "tax_total",
            "total",
            "taxes",
        ]

    def get_taxes(self, obj):
        return [
            {
                "tax_id": t.tax_id,
                "code": t.code,
                "name": t.name,
                "kind": t.kind,
                "rate": str(t.rate),
                "taxable_base": str(t.taxable_base),
                "amount": str(t.amount),
            }
            for t in obj.taxes.all()
        ]


class ElectronicNoteSerializer(serializers.ModelSerializer):
    lines = ElectronicNoteLineSerializer(many=True, read_only=True)
    display_number = serializers.CharField(read_only=True)
    note_type_label = serializers.CharField(source="get_note_type_display", read_only=True)
    adjustment_kind_label = serializers.CharField(source="get_adjustment_kind_display", read_only=True)
    last_email_status = serializers.SerializerMethodField()

    class Meta:
        model = ElectronicNote
        fields = [
            "id",
            "company",
            "environment",
            "note_type",
            "note_type_label",
            "adjustment_kind",
            "adjustment_kind_label",
            "source_invoice",
            "source_invoice_number",
            "source_invoice_prefix",
            "source_invoice_date",
            "source_invoice_cufe",
            "customer",
            "customer_name",
            "customer_dni",
            "customer_snapshot",
            "correction_code",
            "correction_name",
            "operation_type_id",
            "notes",
            "physical_return",
            "location",
            "inventory_received",
            "inventory_movement_id",
            "inventory_state",
            "currency",
            "subtotal_gross",
            "line_discount_total",
            "global_discount_total",
            "subtotal_net",
            "tax_total",
            "withholding_total",
            "total",
            "status",
            "prefix",
            "number",
            "fiscal_number",
            "display_number",
            "cude",
            "matias_uuid",
            "zip_key",
            "quota_state",
            "last_error",
            "rejection_reason",
            "version",
            "issued_at",
            "validated_at",
            "created_at",
            "updated_at",
            "last_email_status",
            "lines",
        ]

    def get_last_email_status(self, obj):
        delivery = obj.email_deliveries.order_by("-attempt", "-created_at").first()
        return delivery.status if delivery else ""


def _note_doc_payload(doc: ElectronicNoteDocument) -> dict:
    token = sign_note_document_token(doc)
    return {
        "id": str(doc.pk),
        "document_type": doc.document_type,
        "status": doc.status,
        "source": doc.source,
        "version": doc.version,
        "name": doc.name,
        "mime_type": doc.mime_type,
        "size_bytes": doc.size_bytes,
        "sha256": doc.sha256,
        "created_at": doc.created_at,
        "signed_path": f"/invoicing/note-documents/{doc.pk}/file/?token={token}",
    }


def _note_deliveries_payload(note: ElectronicNote) -> list[dict]:
    return [
        {
            "id": str(d.pk),
            "attempt": d.attempt,
            "status": d.status,
            "recipients": d.recipients,
            "provider_message_id": d.provider_message_id,
            "error": d.error,
            "sent_at": d.sent_at,
            "created_at": d.created_at,
        }
        for d in note.email_deliveries.order_by("-attempt", "-created_at")
    ]


class ElectronicNoteViewSet(InvoicePortalMixin, viewsets.ViewSet):
    pagination_class = InvoicePagination

    def _queryset(self, request):
        company = self.portal()[0]
        qs = (
            ElectronicNote.objects.filter(company=company)
            .prefetch_related("lines__taxes", "email_deliveries")
            .order_by("-created_at")
        )
        note_type = (request.query_params.get("note_type") or "").strip()
        if note_type in (ElectronicNote.TYPE_CREDIT, ElectronicNote.TYPE_DEBIT):
            qs = qs.filter(note_type=note_type)
        st = (request.query_params.get("status") or "").strip()
        if st:
            qs = qs.filter(status=st)
        reason = (request.query_params.get("correction_code") or "").strip()
        if reason:
            qs = qs.filter(correction_code=reason)
        env = (request.query_params.get("environment") or "").strip()
        if env in ("sandbox", "production"):
            qs = qs.filter(environment=env)
        search = (request.query_params.get("search") or "").strip()
        if search:
            qs = qs.filter(
                Q(fiscal_number__icontains=search)
                | Q(source_invoice_number__icontains=search)
                | Q(customer_name__icontains=search)
                | Q(customer_dni__icontains=search)
                | Q(cude__icontains=search)
            )
        date_from = (request.query_params.get("date_from") or "").strip()
        if date_from:
            qs = qs.filter(created_at__date__gte=date_from)
        date_to = (request.query_params.get("date_to") or "").strip()
        if date_to:
            qs = qs.filter(created_at__date__lte=date_to)
        return qs

    def list(self, request):
        qs = self._queryset(request)
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(qs, request, view=self)
        data = ElectronicNoteSerializer(page, many=True).data
        return paginator.get_paginated_response(data)

    def retrieve(self, request, pk=None):
        company = self.portal()[0]
        note = get_object_or_404(ElectronicNote.objects.prefetch_related("lines__taxes", "email_deliveries"), company=company, pk=pk)
        payload = ElectronicNoteSerializer(note).data
        payload["documents"] = note_document_availability(note)
        payload["document_files"] = [_note_doc_payload(d) for d in note.documents.filter(status="available").order_by("document_type", "-version")]
        payload["deliveries"] = _note_deliveries_payload(note)
        attempt = note.emission_attempts.order_by("-attempt_number").first()
        payload["attempt"] = (
            {
                "id": str(attempt.pk),
                "status": attempt.status,
                "attempt_number": attempt.attempt_number,
                "simulated": attempt.simulated,
                "message": attempt.message,
            }
            if attempt
            else None
        )
        return Response(payload)

    def create(self, request):
        company = resolve_portal_company(self.request, require_explicit=True, allowed_roles=INVOICE_WRITE_ROLES)[0]
        actor = self.request.user
        source_invoice_id = request.data.get("source_invoice_id") or request.data.get("source_invoice")
        if not source_invoice_id:
            raise ValidationError({"source_invoice_id": "Debes seleccionar una factura validada."})
        invoice = get_object_or_404(SalesInvoice, company=company, pk=source_invoice_id)
        try:
            note = save_note_draft(company=company, invoice=invoice, data=request.data, actor=actor)
        except NoteError as exc:
            return Response({"detail": str(exc), "code": exc.code, **exc.details}, status=exc.status_code)
        return Response(ElectronicNoteSerializer(note).data, status=status.HTTP_201_CREATED)

    def partial_update(self, request, pk=None):
        company = resolve_portal_company(self.request, require_explicit=True, allowed_roles=INVOICE_WRITE_ROLES)[0]
        actor = self.request.user
        note = get_object_or_404(ElectronicNote, company=company, pk=pk)
        try:
            updated = save_note_draft(company=company, invoice=note.source_invoice, data=request.data, instance=note, actor=actor)
        except NoteError as exc:
            return Response({"detail": str(exc), "code": exc.code, **exc.details}, status=exc.status_code)
        return Response(ElectronicNoteSerializer(updated).data)

    def destroy(self, request, pk=None):
        company, _member, _actor = resolve_portal_company(self.request, require_explicit=True, allowed_roles=INVOICE_WRITE_ROLES)
        note = get_object_or_404(ElectronicNote, company=company, pk=pk)
        has_inflight_or_uncertain = note.emission_attempts.filter(
            status__in=(
                ElectronicNoteEmissionAttempt.STATUS_QUEUED,
                ElectronicNoteEmissionAttempt.STATUS_SENDING,
                ElectronicNoteEmissionAttempt.STATUS_UNCERTAIN,
            )
        ).exists()
        has_remote_identifier = any(
            isinstance(att.response_summary, dict)
            and any(k in att.response_summary for k in ("uuid", "XmlDocumentKey", "ZipKey", "response"))
            for att in note.emission_attempts.all()
        )
        deletable_unregistered = (
            note.status in (ElectronicNote.STATUS_DRAFT, ElectronicNote.STATUS_REJECTED)
            and not note.matias_uuid
            and not note.cude
            and not note.fiscal_number
            and note.quota_state != ElectronicNote.QUOTA_CONSUMED
            and note.inventory_state != ElectronicNote.INVENTORY_CONFIRMED
            and not has_inflight_or_uncertain
            and not has_remote_identifier
        )
        if not deletable_unregistered:
            return Response(
                {"detail": "Solo se pueden eliminar notas sin registro remoto, sin intentos en curso o inciertos, y sin consumo de cupo o inventario."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        from .notes_emission import release_note_quota

        release_note_quota(note)
        note.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class NoteSummaryView(InvoicePortalMixin, APIView):
    def get(self, request):
        company = self.portal()[0]
        note_type = (request.query_params.get("note_type") or ElectronicNote.TYPE_CREDIT).strip()
        qs = ElectronicNote.objects.filter(company=company, note_type=note_type)
        today = timezone.localdate()
        validated_qs = qs.filter(status=ElectronicNote.STATUS_VALIDATED)
        return Response(
            {
                "note_type": note_type,
                "total_today": str(validated_qs.filter(validated_at__date=today).aggregate(s=Sum("total"))["s"] or Decimal("0.00")),
                "total_month": str(
                    validated_qs.filter(validated_at__year=today.year, validated_at__month=today.month).aggregate(s=Sum("total"))["s"]
                    or Decimal("0.00")
                ),
                "validated_count": validated_qs.count(),
                "draft_count": qs.filter(status=ElectronicNote.STATUS_DRAFT).count(),
                "pending_count": qs.filter(status__in=[ElectronicNote.STATUS_PREPARED, ElectronicNote.STATUS_SENDING, ElectronicNote.STATUS_PENDING, ElectronicNote.STATUS_UNCERTAIN]).count(),
                "rejected_count": qs.filter(status=ElectronicNote.STATUS_REJECTED).count(),
            }
        )


class NoteCatalogsView(InvoicePortalMixin, APIView):
    def get(self, request):
        company = self.portal()[0]
        return Response(get_note_catalogs(company))


class InvoiceNotesContextView(InvoicePortalMixin, APIView):
    def get(self, request, invoice_id):
        company = self.portal()[0]
        invoice = get_object_or_404(SalesInvoice, company=company, pk=invoice_id)
        summary = invoice_adjustment_summary(invoice)
        prior_notes = ElectronicNoteSerializer(
            invoice.electronic_notes.prefetch_related("lines__taxes", "email_deliveries").order_by("-created_at"),
            many=True,
        ).data
        return Response({"summary": summary, "notes": prior_notes})


class NoteIssueView(InvoicePortalMixin, APIView):
    def post(self, request, note_id):
        company = resolve_portal_company(self.request, require_explicit=True, allowed_roles=INVOICE_WRITE_ROLES)[0]
        actor = self.request.user
        note = get_object_or_404(ElectronicNote, company=company, pk=note_id)
        simulate = bool(request.data.get("simulate", False))
        try:
            attempt = start_note_emission(note, actor=actor, simulate=simulate)
        except (FiscalError, NoteError) as exc:
            code = getattr(exc, "code", "note_error")
            if code in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                doc_label = "Nota crédito" if note.note_type == ElectronicNote.TYPE_CREDIT else "Nota débito"
                return Response(
                    quota_error_payload(exc, code=code, company=company, document_type=doc_label),
                    status=getattr(exc, "status_code", 402),
                )
            return Response({"detail": str(exc), "code": code}, status=getattr(exc, "status_code", 400))
        note.refresh_from_db()
        try:
            from apps.pos.models import PosReturn
            from apps.pos.returns_services import _sync_return_from_electronic_note

            for linked_ret in PosReturn.objects.filter(electronic_note=note):
                _sync_return_from_electronic_note(linked_ret.id, actor=actor)
        except Exception:
            pass
        return Response(
            {
                "note_id": str(note.pk),
                "note_status": note.status,
                "fiscal_number": note.fiscal_number or note.display_number,
                "cude": note.cude,
                "attempt": {
                    "id": str(attempt.pk),
                    "status": attempt.status,
                    "attempt_number": attempt.attempt_number,
                    "simulated": attempt.simulated,
                    "message": attempt.message,
                },
            },
            status=status.HTTP_202_ACCEPTED,
        )


class NoteEmissionStatusView(InvoicePortalMixin, APIView):
    def get(self, request, note_id):
        company = self.portal()[0]
        note = get_object_or_404(ElectronicNote, company=company, pk=note_id)
        attempt = note.emission_attempts.order_by("-attempt_number").first()
        return Response(
            {
                "note_id": str(note.pk),
                "note_status": note.status,
                "fiscal_number": note.fiscal_number or note.display_number,
                "cude": note.cude,
                "inventory_state": note.inventory_state,
                "quota_state": note.quota_state,
                "last_error": note.last_error,
                "rejection_reason": note.rejection_reason,
                "validated_at": note.validated_at,
                "attempt": (
                    {
                        "id": str(attempt.pk),
                        "status": attempt.status,
                        "attempt_number": attempt.attempt_number,
                        "fiscal_number": attempt.fiscal_number,
                        "simulated": attempt.simulated,
                        "message": attempt.message,
                    }
                    if attempt
                    else None
                ),
            }
        )


class NoteReconcileView(InvoicePortalMixin, APIView):
    def post(self, request, note_id):
        company = resolve_portal_company(self.request, require_explicit=True, allowed_roles=INVOICE_WRITE_ROLES)[0]
        actor = self.request.user
        note = get_object_or_404(ElectronicNote, company=company, pk=note_id)
        attempt = note.emission_attempts.order_by("-attempt_number").first()
        if not attempt:
            return Response({"detail": "No hay intento de emisión para conciliar."}, status=status.HTTP_404_NOT_FOUND)
        reconcile_note_attempt(attempt.pk, actor=actor)
        note.refresh_from_db()
        try:
            from apps.pos.models import PosReturn
            from apps.pos.returns_services import _sync_return_from_electronic_note

            for linked_ret in PosReturn.objects.filter(electronic_note=note):
                _sync_return_from_electronic_note(linked_ret.id, actor=actor)
        except Exception:
            pass
        return Response({"note_id": str(note.pk), "note_status": note.status, "cude": note.cude})


class NoteInventoryReconfirmView(InvoicePortalMixin, APIView):
    def post(self, request, note_id):
        company = resolve_portal_company(self.request, require_explicit=True, allowed_roles=INVOICE_WRITE_ROLES)[0]
        actor = self.request.user
        note = get_object_or_404(ElectronicNote, company=company, pk=note_id)
        if note.status != ElectronicNote.STATUS_VALIDATED:
            return Response({"detail": "La nota debe estar validada para confirmar inventario."}, status=status.HTTP_409_CONFLICT)
        updated = confirm_note_inventory(note, actor=actor)
        return Response({"note_id": str(updated.pk), "inventory_state": updated.inventory_state})


class NoteDocumentsView(InvoicePortalMixin, APIView):
    def get(self, request, note_id):
        company = self.portal()[0]
        note = get_object_or_404(ElectronicNote, company=company, pk=note_id)
        docs = note.documents.order_by("document_type", "-version")
        return Response(
            {
                "note_id": str(note.pk),
                "status": note.status,
                "environment": note.environment,
                "availability": note_document_availability(note),
                "documents": [_note_doc_payload(d) for d in docs],
            }
        )


class NoteDocumentRecoverView(InvoicePortalMixin, APIView):
    def post(self, request, note_id):
        company = resolve_portal_company(self.request, require_explicit=True, allowed_roles=INVOICE_WRITE_ROLES)[0]
        note = get_object_or_404(ElectronicNote, company=company, pk=note_id)
        try:
            res = recover_note_documents(note)
        except DocumentError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(res)


class NoteDocumentFileView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, document_id):
        token = (request.query_params.get("token") or "").strip()
        try:
            doc_id = read_note_document_token(token)
        except DocumentError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        if str(doc_id) != str(document_id):
            return Response({"detail": "Token de documento inválido."}, status=status.HTTP_403_FORBIDDEN)
        doc = get_object_or_404(ElectronicNoteDocument, pk=document_id)
        content = get_document_storage().get(doc.storage_key)
        disposition = "inline" if request.query_params.get("inline") in ("1", "true", "yes") else "attachment"
        safe_name = (doc.name or "documento.pdf").replace('"', "")
        resp = HttpResponse(content, content_type=doc.mime_type or "application/octet-stream")
        resp["Content-Disposition"] = f'{disposition}; filename="{safe_name}"'
        return resp


class NoteEmailSendView(InvoicePortalMixin, APIView):
    def post(self, request, note_id):
        company = resolve_portal_company(self.request, require_explicit=True, allowed_roles=INVOICE_WRITE_ROLES)[0]
        actor = self.request.user
        note = get_object_or_404(ElectronicNote, company=company, pk=note_id)
        recipients = request.data.get("recipients") or request.data.get("email") or []
        try:
            delivery, created = send_note_email(note, recipients=recipients, actor=actor, force=bool(request.data.get("force", True)))
        except DocumentError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response({"created": created, "delivery": _note_deliveries_payload(note)[0]}, status=status.HTTP_202_ACCEPTED)


class NoteDeliveriesView(InvoicePortalMixin, APIView):
    def get(self, request, note_id):
        company = self.portal()[0]
        note = get_object_or_404(ElectronicNote, company=company, pk=note_id)
        return Response({"deliveries": _note_deliveries_payload(note)})
