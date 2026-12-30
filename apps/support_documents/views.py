from __future__ import annotations

from django.db.models import Exists, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from rest_framework import status
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.radian.services.matias_client import RadianIntegrationError
from apps.support_documents.models import (
    SupportAdjustmentNote,
    SupportAdjustmentNoteEmissionAttempt,
    SupportDocument,
    SupportDocumentConfig,
    SupportDocumentEmissionAttempt,
    SupportDocumentFile,
    SupportDocumentOperation,
)
from apps.support_documents.serializers import (
    SupportAdjustmentNoteSerializer,
    SupportDocumentConfigSerializer,
    SupportDocumentOperationSerializer,
    SupportDocumentSerializer,
)
from apps.support_documents.services.adjustment_notes import (
    AdjustmentNoteError,
    create_adjustment_note_draft,
    emit_adjustment_note,
    reconcile_adjustment_note,
    update_adjustment_note_draft,
)
from apps.support_documents.services.configuration import (
    evaluate_ds_readiness,
    get_or_create_ds_config,
    register_ds_numbering,
    register_ds_software,
    sync_ds_software_and_resolutions,
)
from apps.support_documents.services.documents import (
    build_support_zip_bytes,
    read_support_file_bytes,
    send_support_document_email,
)
from apps.support_documents.services.drafts import (
    SupportDraftError,
    clone_support_document,
    delete_support_document_draft,
    save_support_document_draft,
)
from apps.support_documents.services.emission import (
    SupportEmissionError,
    emit_support_document,
    reconcile_support_document,
)
from apps.support_documents.services.recovery import (
    diagnose_support_document,
    escalate_support_document_review,
)
from apps.support_documents.services.weekly_accumulation import (
    group_operations_into_support_document,
    register_weekly_operation,
)
from apps.tenants.models import TenantUser
from apps.tenants.portal_access import resolve_portal_company

DS_ADMIN_ROLES = {TenantUser.Role.OWNER, TenantUser.Role.ADMIN}


class SupportDocumentConfigView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        if request.query_params.get("sync") == "1":
            try:
                sync_ds_software_and_resolutions(company)
            except RadianIntegrationError:
                pass
        cfg = get_or_create_ds_config(company)
        return Response(
            {
                "config": SupportDocumentConfigSerializer(cfg).data,
                "readiness": evaluate_ds_readiness(company),
            }
        )

    def post(self, request):
        company, _, _ = resolve_portal_company(request, allowed_roles=DS_ADMIN_ROLES)
        action = str(request.data.get("action") or "software")
        try:
            if action == "numbering":
                cfg = register_ds_numbering(company, request.data)
            else:
                cfg = register_ds_software(company, request.data)
        except RadianIntegrationError as exc:
            return Response({"detail": exc.message, "error_code": exc.error_code}, status=exc.status_code or 400)
        return Response(
            {
                "config": SupportDocumentConfigSerializer(cfg).data,
                "readiness": evaluate_ds_readiness(company),
            }
        )


class SupportDocumentListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        last_accepted_sim = (
            SupportDocumentEmissionAttempt.objects.filter(document_id=OuterRef("pk"), status="accepted")
            .order_by("-attempt_number", "-created_at")
            .values("simulated")[:1]
        )
        has_real_accepted_attempt = Exists(
            SupportDocumentEmissionAttempt.objects.filter(
                document_id=OuterRef("pk"), status="accepted", simulated=False
            )
        )
        base_qs = (
            SupportDocument.objects.select_related("supplier", "supplier__contact")
            .annotate(
                latest_accepted_simulated=Coalesce(Subquery(last_accepted_sim), Value(False)),
                has_real_accepted=has_real_accepted_attempt,
            )
            .filter(company=company, environment=company.environment)
        )
        sim_filter = Q(is_simulated=True) | Q(latest_accepted_simulated=True)
        real_accepted_qs = base_qs.filter(
            status=SupportDocument.STATUS_VALIDATED,
            is_simulated=False,
            latest_accepted_simulated=False,
            has_real_accepted=True,
        )
        real_base_qs = base_qs.exclude(sim_filter)
        sim_base_qs = base_qs.filter(sim_filter)

        qs = base_qs
        scope = str(request.query_params.get("scope") or "all").strip().lower()
        if scope == "real":
            qs = qs.exclude(sim_filter)
        elif scope == "simulated":
            qs = qs.filter(sim_filter)

        status_filter = str(request.query_params.get("status") or "").strip()
        mode_filter = str(request.query_params.get("mode") or "").strip()
        residence_filter = str(request.query_params.get("residence") or "").strip()
        query = str(request.query_params.get("query") or "").strip()

        if status_filter:
            qs = qs.filter(status=status_filter)
        if mode_filter:
            qs = qs.filter(generation_mode=mode_filter)
        if residence_filter:
            qs = qs.filter(supplier__tax_residence=residence_filter)
        if query:
            qs = qs.filter(
                Q(fiscal_number__icontains=query)
                | Q(internal_reference__icontains=query)
                | Q(cuds__icontains=query)
                | Q(supplier__contact__company_name__icontains=query)
                | Q(supplier__contact__dni__icontains=query)
            )

        kpis = {
            # Solo documentos reales con aceptación fiscal confirmada (excluye borradores, rechazados y simulados).
            "total_count": real_accepted_qs.count(),
            "total_value": str(real_accepted_qs.aggregate(s=Sum("total_fiscal"))["s"] or 0),
            "pending_count": real_base_qs.filter(
                status__in=[
                    SupportDocument.STATUS_DRAFT,
                    SupportDocument.STATUS_PENDING,
                    SupportDocument.STATUS_PROCESSING,
                    SupportDocument.STATUS_VERIFYING,
                ]
            ).count(),
            "draft_or_rejected_count": real_base_qs.filter(
                status__in=[SupportDocument.STATUS_DRAFT, SupportDocument.STATUS_REJECTED]
            ).count(),
            "adjusted_count": real_accepted_qs.filter(
                commercial_status__in=[SupportDocument.COMMERCIAL_ADJUSTED, SupportDocument.COMMERCIAL_CANCELLED]
            ).count(),
            "simulated_count": sim_base_qs.count(),
        }
        return Response({"kpis": kpis, "results": SupportDocumentSerializer(qs[:100], many=True).data})

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        try:
            doc = save_support_document_draft(company=company, data=request.data, user=request.user)
        except SupportDraftError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(SupportDocumentSerializer(doc).data, status=status.HTTP_201_CREATED)


class SupportDocumentDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, document_id):
        company, _, _ = resolve_portal_company(request)
        doc = (
            SupportDocument.objects.select_related("supplier", "supplier__contact")
            .prefetch_related("lines__taxes", "lines__withholdings", "files", "adjustment_notes")
            .filter(id=document_id, company=company, environment=company.environment)
            .first()
        )
        if not doc:
            return Response({"detail": "Documento Soporte no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        return Response(
            {
                "document": SupportDocumentSerializer(doc).data,
                "diagnosis": diagnose_support_document(doc),
                "adjustment_notes": SupportAdjustmentNoteSerializer(doc.adjustment_notes.all(), many=True).data,
            }
        )

    def put(self, request, document_id):
        company, _, _ = resolve_portal_company(request)
        doc = SupportDocument.objects.filter(id=document_id, company=company, environment=company.environment).first()
        if not doc:
            return Response({"detail": "Documento Soporte no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        try:
            updated = save_support_document_draft(company=company, data=request.data, instance=doc, user=request.user)
        except SupportDraftError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(SupportDocumentSerializer(updated).data)

    def delete(self, request, document_id):
        company, _, _ = resolve_portal_company(request)
        doc = SupportDocument.objects.filter(id=document_id, company=company, environment=company.environment).first()
        if not doc:
            return Response({"detail": "Documento Soporte no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        try:
            delete_support_document_draft(doc)
        except SupportDraftError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response({"success": True})


class SupportDocumentEmitView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, document_id):
        company, _, _ = resolve_portal_company(request)
        doc = SupportDocument.objects.filter(id=document_id, company=company, environment=company.environment).first()
        if not doc:
            return Response({"detail": "Documento Soporte no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        simulate = bool(request.data.get("simulate", False)) and company.environment == "sandbox"
        try:
            emitted = emit_support_document(doc, user=request.user, simulate=simulate)
        except SupportEmissionError as exc:
            if exc.code in ("quota_missing", "quota_exhausted"):
                from apps.billing.services import quota_error_payload

                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Documento Soporte"),
                    status=exc.status_code,
                )
            payload = {"detail": str(exc), "code": exc.code}
            if getattr(exc, "config_url", ""):
                payload["config_url"] = exc.config_url
            return Response(payload, status=exc.status_code)
        return Response(SupportDocumentSerializer(emitted).data)


class SupportDocumentReconcileView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, document_id):
        company, _, _ = resolve_portal_company(request)
        doc = SupportDocument.objects.filter(id=document_id, company=company, environment=company.environment).first()
        if not doc:
            return Response({"detail": "Documento Soporte no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        try:
            reconciled = reconcile_support_document(doc)
        except SupportEmissionError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        except RadianIntegrationError as exc:
            return Response({"detail": exc.message, "error_code": exc.error_code}, status=exc.status_code or 503)
        return Response(SupportDocumentSerializer(reconciled).data)


class SupportDocumentCloneView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, document_id):
        company, _, _ = resolve_portal_company(request)
        doc = SupportDocument.objects.filter(id=document_id, company=company, environment=company.environment).first()
        if not doc:
            return Response({"detail": "Documento Soporte no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        cloned = clone_support_document(doc, user=request.user)
        return Response(SupportDocumentSerializer(cloned).data, status=status.HTTP_201_CREATED)


class SupportDocumentEscalateView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, document_id):
        company, _, _ = resolve_portal_company(request)
        doc = SupportDocument.objects.filter(id=document_id, company=company, environment=company.environment).first()
        if not doc:
            return Response({"detail": "Documento Soporte no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        review = escalate_support_document_review(doc, user=request.user, reason=str(request.data.get("reason") or ""))
        return Response({"review_id": str(review.id), "reference": review.reference, "status": review.status}, status=201)


class SupportDocumentZipDownloadView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, document_id):
        company, _, _ = resolve_portal_company(request)
        doc = SupportDocument.objects.filter(id=document_id, company=company, environment=company.environment).first()
        if not doc:
            return Response({"detail": "Documento Soporte no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        zip_bytes = build_support_zip_bytes(doc)
        num = doc.fiscal_number or doc.internal_reference or str(doc.id)[:8]
        resp = HttpResponse(zip_bytes, content_type="application/zip")
        resp["Content-Disposition"] = f'attachment; filename="DS_{num}.zip"'
        return resp


class SupportDocumentSendEmailView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, document_id):
        company, _, _ = resolve_portal_company(request)
        doc = SupportDocument.objects.select_related("supplier__contact").filter(
            id=document_id, company=company, environment=company.environment
        ).first()
        if not doc:
            return Response({"detail": "Documento Soporte no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        recipient = str(request.data.get("recipient_email") or doc.supplier.contact.email or "").strip()
        try:
            res = send_support_document_email(doc, recipient_email=recipient)
        except Exception as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(res)


class SupportAdjustmentNoteZipDownloadView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, note_id):
        company, _, _ = resolve_portal_company(request)
        note = SupportAdjustmentNote.objects.filter(
            id=note_id, company=company, environment=company.environment
        ).first()
        if not note:
            return Response({"detail": "Nota de Ajuste no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        zip_bytes = build_support_zip_bytes(note)
        num = note.fiscal_number or note.internal_reference or str(note.id)[:8]
        resp = HttpResponse(zip_bytes, content_type="application/zip")
        resp["Content-Disposition"] = f'attachment; filename="NA_{num}.zip"'
        return resp


class SupportAdjustmentNoteSendEmailView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, note_id):
        company, _, _ = resolve_portal_company(request)
        note = SupportAdjustmentNote.objects.select_related("source_document__supplier__contact").filter(
            id=note_id, company=company, environment=company.environment
        ).first()
        if not note:
            return Response({"detail": "Nota de Ajuste no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        recipient = str(request.data.get("recipient_email") or note.source_document.supplier.contact.email or "").strip()
        try:
            res = send_support_document_email(note, recipient_email=recipient)
        except Exception as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(res)


class SupportDocumentFileDownloadView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, file_id):
        company, _, _ = resolve_portal_company(request)
        f = SupportDocumentFile.objects.select_related("support_document", "adjustment_note").filter(id=file_id).first()
        if not f:
            return Response({"detail": "Archivo no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        owner_company_id = f.support_document.company_id if f.support_document_id else f.adjustment_note.company_id
        if owner_company_id != company.id:
            return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)
        content = read_support_file_bytes(f)
        resp = HttpResponse(content, content_type=f.mime_type or "application/octet-stream")
        resp["Content-Disposition"] = f'attachment; filename="{f.file_name}"'
        return resp


class WeeklyOperationsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        ops = SupportDocumentOperation.objects.select_related("supplier", "supplier__contact").filter(
            company=company, environment=company.environment
        ).order_by("-operation_date", "-created_at")[:100]
        return Response({"results": SupportDocumentOperationSerializer(ops, many=True).data})

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        try:
            op = register_weekly_operation(company=company, data=request.data)
        except SupportDraftError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(SupportDocumentOperationSerializer(op).data, status=status.HTTP_201_CREATED)


class WeeklyOperationsGroupView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        try:
            doc = group_operations_into_support_document(
                company=company,
                supplier_id=request.data.get("supplier_id"),
                fiscal_week=str(request.data.get("fiscal_week") or ""),
                operation_ids=request.data.get("operation_ids") or None,
                user=request.user,
            )
        except SupportDraftError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(SupportDocumentSerializer(doc).data, status=status.HTTP_201_CREATED)


class AdjustmentNoteListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        last_accepted_sim = (
            SupportAdjustmentNoteEmissionAttempt.objects.filter(note_id=OuterRef("pk"), status="accepted")
            .order_by("-attempt_number", "-created_at")
            .values("simulated")[:1]
        )
        has_real_accepted_attempt = Exists(
            SupportAdjustmentNoteEmissionAttempt.objects.filter(
                note_id=OuterRef("pk"), status="accepted", simulated=False
            )
        )
        base_qs = (
            SupportAdjustmentNote.objects.select_related(
                "source_document", "source_document__supplier", "source_document__supplier__contact"
            )
            .annotate(
                latest_accepted_simulated=Coalesce(Subquery(last_accepted_sim), Value(False)),
                has_real_accepted=has_real_accepted_attempt,
            )
            .filter(company=company, environment=company.environment)
        )
        sim_filter = Q(is_simulated=True) | Q(latest_accepted_simulated=True)
        real_accepted_qs = base_qs.filter(
            status=SupportDocument.STATUS_VALIDATED,
            is_simulated=False,
            latest_accepted_simulated=False,
            has_real_accepted=True,
        )
        sim_base_qs = base_qs.filter(sim_filter)

        scope = str(request.query_params.get("scope") or "all").strip().lower()
        qs = base_qs
        if scope == "real":
            qs = qs.exclude(sim_filter)
        elif scope == "simulated":
            qs = qs.filter(sim_filter)

        kpis = {
            "total_count": real_accepted_qs.count(),
            "validated_count": real_accepted_qs.count(),
            "total_value": str(real_accepted_qs.aggregate(s=Sum("total_fiscal"))["s"] or 0),
            "simulated_count": sim_base_qs.count(),
        }
        return Response({"kpis": kpis, "results": SupportAdjustmentNoteSerializer(qs[:100], many=True).data})

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        try:
            note = create_adjustment_note_draft(
                company=company,
                source_document_id=request.data.get("source_document_id"),
                data=request.data,
                user=request.user,
            )
        except AdjustmentNoteError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(SupportAdjustmentNoteSerializer(note).data, status=status.HTTP_201_CREATED)


class AdjustmentNoteDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, note_id):
        company, _, _ = resolve_portal_company(request)
        note = (
            SupportAdjustmentNote.objects.select_related(
                "source_document", "source_document__supplier", "source_document__supplier__contact"
            )
            .prefetch_related("lines")
            .filter(id=note_id, company=company, environment=company.environment)
            .first()
        )
        if not note:
            return Response({"detail": "Nota de Ajuste no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        return Response(SupportAdjustmentNoteSerializer(note).data)

    def put(self, request, note_id):
        company, _, _ = resolve_portal_company(request)
        note = SupportAdjustmentNote.objects.select_related("source_document").filter(
            id=note_id, company=company, environment=company.environment
        ).first()
        if not note:
            return Response({"detail": "Nota de Ajuste no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        try:
            updated = update_adjustment_note_draft(note, data=request.data)
        except AdjustmentNoteError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(SupportAdjustmentNoteSerializer(updated).data)


class AdjustmentNoteEmitView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, note_id):
        company, _, _ = resolve_portal_company(request)
        note = SupportAdjustmentNote.objects.filter(id=note_id, company=company, environment=company.environment).first()
        if not note:
            return Response({"detail": "Nota de Ajuste no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        simulate = bool(request.data.get("simulate", False)) and company.environment == "sandbox"
        try:
            emitted = emit_adjustment_note(note, user=request.user, simulate=simulate)
        except AdjustmentNoteError as exc:
            payload = {"detail": str(exc), "code": exc.code}
            if getattr(exc, "config_url", ""):
                payload["config_url"] = exc.config_url
            return Response(payload, status=exc.status_code)
        return Response(SupportAdjustmentNoteSerializer(emitted).data)


class AdjustmentNoteReconcileView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, note_id):
        company, _, _ = resolve_portal_company(request)
        note = SupportAdjustmentNote.objects.filter(id=note_id, company=company, environment=company.environment).first()
        if not note:
            return Response({"detail": "Nota de Ajuste no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        try:
            reconciled = reconcile_adjustment_note(note)
        except AdjustmentNoteError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        except RadianIntegrationError as exc:
            return Response({"detail": exc.message, "error_code": exc.error_code}, status=exc.status_code or 503)
        return Response(SupportAdjustmentNoteSerializer(reconciled).data)


class SupportDocumentAdminOverviewView(APIView):
    permission_classes = [IsAuthenticated, IsAdminUser]

    def get(self, request):
        configs = SupportDocumentConfig.objects.select_related("company").order_by("company__legal_name")[:100]
        rows = [
            {
                "company_id": str(c.company_id),
                "company_name": c.company.legal_name,
                "environment": c.environment,
                "software_configured": bool(c.software_id or c.software_identification),
                "ds_numbering_active": c.ds_active,
                "na_numbering_active": c.na_active,
                "documents_count": SupportDocument.objects.filter(company=c.company, environment=c.environment).count(),
                "adjustment_notes_count": SupportAdjustmentNote.objects.filter(
                    company=c.company, environment=c.environment
                ).count(),
            }
            for c in configs
        ]
        return Response(
            {
                "totals": {
                    "configured": len(rows),
                    "support_documents": SupportDocument.objects.count(),
                    "adjustment_notes": SupportAdjustmentNote.objects.count(),
                },
                "companies": rows,
            }
        )
