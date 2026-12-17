from __future__ import annotations

from django.db.models import Count, Q
from django.http import HttpResponse
from rest_framework import status
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.companies.models import Company
from apps.radian.models import (
    RadianCompanyConfig,
    RadianDeadline,
    RadianDocument,
    RadianDocumentFile,
    RadianEvent,
    RadianImportJob,
    RadianMailboxMessage,
    RadianReceptionPerson,
    RadianUsageRecord,
)
from apps.radian.serializers import (
    RadianCompanyConfigSerializer,
    RadianDocumentSerializer,
    RadianEventSerializer,
    RadianImportJobSerializer,
    RadianMailboxMessageSerializer,
    RadianReceptionPersonSerializer,
)
from apps.radian.services.configuration import (
    bootstrap_radian_for_company,
    create_reception_person,
    delete_reception_person,
    get_or_create_radian_config,
    register_event_numbering,
    set_default_reception_person,
    set_events_mode,
    sync_event_numbering,
    sync_reception_people,
    update_reception_person,
)
from apps.radian.services.documents import read_radian_file_bytes, sync_and_store_reception_files
from apps.radian.services.events import (
    cancel_pending_event,
    delete_reception_document,
    reconcile_event_status,
    resend_event_email,
    send_bulk_ack_030,
    send_individual_event,
    send_tacit_acceptance_034,
)
from apps.radian.services.imports import import_by_bulk_keys, import_by_excel, import_by_track_id
from apps.radian.services.mailbox import (
    get_mailbox_message_detail,
    retry_mailbox_message,
    sync_mailbox_address,
    sync_mailbox_messages,
    sync_mailbox_quota,
)
from apps.radian.services.matias_client import RadianIntegrationError
from apps.radian.services.recovery import diagnose_radian_document, escalate_to_fiscal_review
from apps.radian.services.synchronization import sync_issued_credit_invoices, sync_received_documents
from apps.tenants.models import TenantUser
from apps.tenants.portal_access import resolve_portal_company

RADIAN_ADMIN_ROLES = {TenantUser.Role.OWNER, TenantUser.Role.ADMIN}


def _handle_radian_error(exc: RadianIntegrationError, *, company=None) -> Response:
    err_upper = (exc.error_code or "").upper()
    msg_upper = (exc.message or "").upper()
    is_quota = exc.status_code == 402 or "QUOTA" in err_upper or "CUPO" in msg_upper
    payload: dict[str, Any] = {
        "success": False,
        "detail": exc.message,
        "error_code": exc.error_code,
        "payload": exc.payload,
    }
    if is_quota:
        from apps.billing.services import get_quota_snapshot

        payload["code"] = "quota_exhausted"
        payload["quota_exhausted"] = True
        payload["quota_info"] = get_quota_snapshot(company, document_type="Evento RADIAN")
    return Response(
        payload,
        status=exc.status_code if 400 <= exc.status_code < 600 else status.HTTP_400_BAD_REQUEST,
    )


class RadianSummaryView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        config = get_or_create_radian_config(company)
        env = config.environment
        docs = RadianDocument.objects.filter(company=company, environment=env, is_deleted=False)
        received_qs = docs.filter(direction=RadianDocument.DIRECTION_RECEIVED)
        issued_qs = docs.filter(direction=RadianDocument.DIRECTION_ISSUED)

        kpis = {
            "received_total": received_qs.count(),
            "pending_management": received_qs.filter(
                radian_state__in=[RadianDocument.STATE_PENDING_030, RadianDocument.STATE_ACKED_030, RadianDocument.STATE_RECEIVED_032]
            ).count(),
            "accepted_total": docs.filter(
                radian_state__in=[RadianDocument.STATE_ACCEPTED_033, RadianDocument.STATE_TACIT_034]
            ).count(),
            "requires_attention": docs.filter(
                radian_state__in=[RadianDocument.STATE_REQUIRES_ATTENTION, RadianDocument.STATE_CLAIMED_031]
            ).count(),
            "issued_credit_total": issued_qs.count(),
            "expiring_deadlines": RadianDeadline.objects.filter(
                company=company,
                environment=env,
                status__in=["expiring_soon", "tacit_eligible"],
            ).count(),
        }
        return Response(
            {
                "kpis": kpis,
                "config": RadianCompanyConfigSerializer(config).data,
                "usage": {
                    "events_count": RadianUsageRecord.objects.filter(
                        company=company, environment=env, usage_type__startswith="event_"
                    ).count(),
                    "mailbox_receptions_count": RadianUsageRecord.objects.filter(
                        company=company, environment=env, usage_type="mailbox_reception"
                    ).count(),
                },
            }
        )


class RadianConfigView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        sync_remote = request.query_params.get("sync") == "1"
        bootstrap = bootstrap_radian_for_company(company, sync_remote=sync_remote)
        config = get_or_create_radian_config(company)

        people = RadianReceptionPerson.objects.filter(
            company=company,
            environment=config.environment,
            is_active=True,
        ).order_by("-is_default", "first_name", "last_name")
        return Response(
            {
                "config": RadianCompanyConfigSerializer(config).data,
                "people": RadianReceptionPersonSerializer(people, many=True).data,
                "bootstrap": bootstrap,
            }
        )


class RadianModeView(APIView):
    permission_classes = [IsAuthenticated]

    def put(self, request):
        company, _, _ = resolve_portal_company(request, allowed_roles=RADIAN_ADMIN_ROLES)
        send_events = request.data.get("send_events")
        if not isinstance(send_events, bool):
            return Response(
                {"detail": "Debes indicar send_events como booleano (true o false)."},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )
        try:
            config = set_events_mode(company, send_events=send_events)
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response({"config": RadianCompanyConfigSerializer(config).data})


class RadianNumberingView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request, allowed_roles=RADIAN_ADMIN_ROLES)
        try:
            data = sync_event_numbering(company)
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response(
            {
                "has_active_numbering": data["has_active_numbering"],
                "ranges": data["ranges"],
                "config": RadianCompanyConfigSerializer(data["config"]).data,
            }
        )

    def post(self, request):
        company, _, _ = resolve_portal_company(request, allowed_roles=RADIAN_ADMIN_ROLES)
        try:
            data = register_event_numbering(company, request.data)
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response(
            {
                "has_active_numbering": data["has_active_numbering"],
                "ranges": data["ranges"],
                "config": RadianCompanyConfigSerializer(data["config"]).data,
            },
            status=status.HTTP_201_CREATED,
        )


class RadianReceptionPeopleView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        config = get_or_create_radian_config(company)
        if request.query_params.get("sync") == "1":
            try:
                sync_reception_people(company)
            except RadianIntegrationError as exc:
                return _handle_radian_error(exc)
        people = RadianReceptionPerson.objects.filter(
            company=company,
            environment=config.environment,
            is_active=True,
        ).order_by("-is_default", "first_name", "last_name")
        return Response({"results": RadianReceptionPersonSerializer(people, many=True).data})

    def post(self, request):
        company, _, _ = resolve_portal_company(request, allowed_roles=RADIAN_ADMIN_ROLES)
        for field in ("dni", "first_name", "last_name"):
            if not str(request.data.get(field) or "").strip():
                return Response(
                    {"detail": f"El campo {field} es obligatorio."},
                    status=status.HTTP_422_UNPROCESSABLE_ENTITY,
                )
        try:
            person = create_reception_person(company, request.data)
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response(RadianReceptionPersonSerializer(person).data, status=status.HTTP_201_CREATED)


class RadianReceptionPersonDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def put(self, request, person_uuid: str):
        company, _, _ = resolve_portal_company(request, allowed_roles=RADIAN_ADMIN_ROLES)
        try:
            person = update_reception_person(company, person_uuid, request.data)
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response(RadianReceptionPersonSerializer(person).data)

    def delete(self, request, person_uuid: str):
        company, _, _ = resolve_portal_company(request, allowed_roles=RADIAN_ADMIN_ROLES)
        try:
            config = delete_reception_person(company, person_uuid)
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response({"config": RadianCompanyConfigSerializer(config).data})


class RadianReceptionPersonDefaultView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, person_uuid: str):
        company, _, _ = resolve_portal_company(request, allowed_roles=RADIAN_ADMIN_ROLES)
        try:
            config = set_default_reception_person(company, person_uuid)
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response({"config": RadianCompanyConfigSerializer(config).data})


class RadianMailboxView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        config = get_or_create_radian_config(company)
        status_filter = str(request.query_params.get("status") or "").strip().upper()
        query = str(request.query_params.get("query") or "").strip()
        qs = RadianMailboxMessage.objects.filter(company=company, environment=config.environment)
        if status_filter:
            qs = qs.filter(status=status_filter)
        if query:
            qs = qs.filter(Q(subject__icontains=query) | Q(from_email__icontains=query))
        qs = qs.order_by("-received_at", "-created_at")[:100]
        return Response(
            {
                "address": config.mailbox_address,
                "provisioned": config.mailbox_provisioned,
                "quota": config.last_mailbox_quota,
                "results": RadianMailboxMessageSerializer(qs, many=True).data,
            }
        )


class RadianMailboxSyncView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        try:
            sync_mailbox_address(company)
            sync_mailbox_quota(company)
            messages = sync_mailbox_messages(company, limit=30)
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response({"synced": len(messages)})


class RadianMailboxMessageActionView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, matias_message_id: int):
        company, _, _ = resolve_portal_company(request)
        try:
            detail = get_mailbox_message_detail(company, matias_message_id)
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response({"data": detail})

    def post(self, request, matias_message_id: int):
        company, _, _ = resolve_portal_company(request)
        try:
            data = retry_mailbox_message(company, matias_message_id)
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response(data, status=status.HTTP_202_ACCEPTED)


class RadianDocumentsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        config = get_or_create_radian_config(company)
        direction = str(request.query_params.get("direction") or "received").strip()
        state_filter = str(request.query_params.get("state") or "").strip()
        query = str(request.query_params.get("query") or "").strip()

        qs = (
            RadianDocument.objects.filter(
                company=company,
                environment=config.environment,
                is_deleted=False,
            )
            .prefetch_related("events", "events__attempts", "files")
            .select_related("deadline")
        )
        if direction in {RadianDocument.DIRECTION_RECEIVED, RadianDocument.DIRECTION_ISSUED}:
            qs = qs.filter(direction=direction)
        if state_filter:
            qs = qs.filter(radian_state=state_filter)
        if query:
            qs = qs.filter(
                Q(folio__icontains=query)
                | Q(cufe_cude__icontains=query)
                | Q(issuer_name__icontains=query)
                | Q(issuer_nit__icontains=query)
                | Q(receiver_name__icontains=query)
                | Q(receiver_nit__icontains=query)
            )
        qs = qs.order_by("-issue_date", "-created_at")[:100]
        return Response({"results": RadianDocumentSerializer(qs, many=True).data})


class RadianDocumentsSyncView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        direction = str(request.data.get("direction") or "all")
        synced_received = 0
        synced_issued = 0
        try:
            if direction in {"all", "received"}:
                synced_received = len(sync_received_documents(company, limit=30))
            if direction in {"all", "issued"}:
                synced_issued = len(sync_issued_credit_invoices(company))
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response({"synced_received": synced_received, "synced_issued": synced_issued})


class RadianDocumentDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, document_id):
        company, _, _ = resolve_portal_company(request)
        doc = (
            RadianDocument.objects.filter(
                id=document_id,
                company=company,
                is_deleted=False,
            )
            .prefetch_related("events", "events__attempts", "files")
            .select_related("deadline")
            .first()
        )
        if not doc:
            return Response({"detail": "Documento RADIAN no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        return Response(
            {
                "document": RadianDocumentSerializer(doc).data,
                "diagnosis": diagnose_radian_document(doc),
            }
        )

    def delete(self, request, document_id):
        company, _, _ = resolve_portal_company(request, allowed_roles=RADIAN_ADMIN_ROLES)
        doc = RadianDocument.objects.filter(id=document_id, company=company, is_deleted=False).first()
        if not doc:
            return Response({"detail": "Documento RADIAN no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        try:
            delete_reception_document(company, doc)
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response({"success": True})


class RadianDocumentFilesSyncView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, document_id):
        company, _, _ = resolve_portal_company(request)
        doc = RadianDocument.objects.filter(id=document_id, company=company, is_deleted=False).first()
        if not doc:
            return Response({"detail": "Documento RADIAN no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        try:
            files = sync_and_store_reception_files(company, doc)
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response({"files_count": len(files)})


class RadianDocumentFileDownloadView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, document_id, file_id):
        company, _, _ = resolve_portal_company(request)
        doc_file = RadianDocumentFile.objects.select_related("document").filter(
            id=file_id,
            document_id=document_id,
            document__company=company,
            document__is_deleted=False,
        ).first()
        if not doc_file:
            return Response({"detail": "Archivo no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        content = read_radian_file_bytes(doc_file)
        resp = HttpResponse(content, content_type=doc_file.mime_type or "application/octet-stream")
        resp["Content-Disposition"] = f'attachment; filename="{doc_file.file_name}"'
        return resp


class RadianImportTrackIdView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        track_id = str(request.data.get("trackId") or request.data.get("cufe") or "").strip()
        try:
            result = import_by_track_id(
                company,
                user=request.user,
                track_id=track_id,
                reception_person_uuid=str(request.data.get("reception_person_uuid") or ""),
            )
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response(
            {
                "job": RadianImportJobSerializer(result["job"]).data,
                "document": RadianDocumentSerializer(result["document"]).data,
            },
            status=status.HTTP_201_CREATED,
        )


class RadianImportExcelView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        uploaded = request.FILES.get("file")
        if uploaded:
            file_bytes = uploaded.read()
        elif request.data.get("document_base64"):
            import base64

            try:
                file_bytes = base64.b64decode(request.data["document_base64"])
            except Exception:
                return Response({"detail": "El archivo base64 no es válido."}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        else:
            return Response({"detail": "Debes adjuntar un archivo Excel (.xlsx/.xls)."}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        try:
            result = import_by_excel(
                company,
                user=request.user,
                file_bytes=file_bytes,
                expected_receiver_nit=str(request.data.get("expected_receiver_nit") or company.nit),
                reception_person_uuid=str(request.data.get("reception_person_uuid") or ""),
            )
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response({"job": RadianImportJobSerializer(result["job"]).data}, status=status.HTTP_201_CREATED)


class RadianImportBulkKeysView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        keys = request.data.get("document_keys") or []
        if isinstance(keys, str):
            keys = [line.strip() for line in keys.splitlines() if line.strip()]
        try:
            result = import_by_bulk_keys(
                company,
                user=request.user,
                document_keys=keys,
                expected_receiver_nit=str(request.data.get("expected_receiver_nit") or company.nit),
                reception_person_uuid=str(request.data.get("reception_person_uuid") or ""),
            )
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response({"job": RadianImportJobSerializer(result["job"]).data}, status=status.HTTP_201_CREATED)


class RadianImportHistoryView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        config = get_or_create_radian_config(company)
        jobs = RadianImportJob.objects.filter(
            company=company,
            environment=config.environment,
        ).prefetch_related("items")[:30]
        return Response({"results": RadianImportJobSerializer(jobs, many=True).data})


class RadianSendEventView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, document_id):
        company, _, _ = resolve_portal_company(request)
        doc = RadianDocument.objects.filter(id=document_id, company=company, is_deleted=False).first()
        if not doc:
            return Response({"detail": "Documento RADIAN no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        event_code = str(request.data.get("code") or request.data.get("event_code") or "").strip()
        try:
            ev = send_individual_event(
                company,
                doc,
                event_code=event_code,
                notes=str(request.data.get("notes") or ""),
                claim_code=str(request.data.get("claim_code") or ""),
                reception_person_uuid=str(request.data.get("reception_person_uuid") or ""),
            )
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response({"event": RadianEventSerializer(ev).data})


class RadianBulkAckView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        doc_ids = request.data.get("document_ids") or []
        docs = list(RadianDocument.objects.filter(company=company, id__in=doc_ids, is_deleted=False))
        try:
            data = send_bulk_ack_030(
                company,
                docs,
                reception_person_uuid=str(request.data.get("reception_person_uuid") or ""),
            )
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response(data)


class RadianTacitAcceptanceView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, document_id):
        company, _, _ = resolve_portal_company(request)
        doc = RadianDocument.objects.filter(id=document_id, company=company, is_deleted=False).first()
        if not doc:
            return Response({"detail": "Documento RADIAN no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        try:
            ev = send_tacit_acceptance_034(
                company,
                doc,
                notes=str(request.data.get("notes") or ""),
                goods_receipt_id=str(request.data.get("goods_receipt_id") or ""),
                goods_receipt_cude=str(request.data.get("goods_receipt_cude") or ""),
                goods_receipt_date=str(request.data.get("goods_receipt_date") or ""),
            )
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response({"event": RadianEventSerializer(ev).data})


class RadianEventCancelView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, event_id):
        company, _, _ = resolve_portal_company(request)
        event = RadianEvent.objects.select_related("document").filter(id=event_id, company=company).first()
        if not event:
            return Response({"detail": "Evento RADIAN no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        try:
            ev = cancel_pending_event(company, event)
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response({"event": RadianEventSerializer(ev).data})


class RadianEventResendMailView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, event_id):
        company, _, _ = resolve_portal_company(request)
        event = RadianEvent.objects.select_related("document").filter(id=event_id, company=company).first()
        if not event:
            return Response({"detail": "Evento RADIAN no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        try:
            data = resend_event_email(company, event)
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response(data)


class RadianEventReconcileView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, event_id):
        company, _, _ = resolve_portal_company(request)
        event = RadianEvent.objects.select_related("document").filter(id=event_id, company=company).first()
        if not event:
            return Response({"detail": "Evento RADIAN no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        try:
            ev = reconcile_event_status(company, event)
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response({"event": RadianEventSerializer(ev).data})


class RadianDocumentDiagnoseView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, document_id):
        company, _, _ = resolve_portal_company(request)
        doc = RadianDocument.objects.filter(id=document_id, company=company, is_deleted=False).first()
        if not doc:
            return Response({"detail": "Documento RADIAN no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        for ev in doc.events.filter(status__in=[RadianEvent.STATUS_UNKNOWN, RadianEvent.STATUS_PROCESSING]):
            try:
                reconcile_event_status(company, ev)
            except RadianIntegrationError:
                pass
        doc.refresh_from_db()
        return Response(
            {
                "diagnosis": diagnose_radian_document(doc),
                "document": RadianDocumentSerializer(doc).data,
            }
        )


class RadianDocumentEscalateView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, document_id):
        company, _, _ = resolve_portal_company(request)
        doc = RadianDocument.objects.filter(id=document_id, company=company, is_deleted=False).first()
        if not doc:
            return Response({"detail": "Documento RADIAN no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        review = escalate_to_fiscal_review(
            doc,
            user=request.user,
            reason=str(request.data.get("reason") or ""),
        )
        return Response(
            {"review_id": str(review.id), "reference": review.reference, "status": review.status},
            status=status.HTTP_201_CREATED,
        )


class RadianAdminOverviewView(APIView):
    """Supervisión global de RADIAN en el panel administrativo de NUVVI."""

    permission_classes = [IsAuthenticated, IsAdminUser]

    def get(self, request):
        configs = RadianCompanyConfig.objects.select_related("company").order_by("company__legal_name")[:100]
        rows = []
        for cfg in configs:
            docs_qs = RadianDocument.objects.filter(company=cfg.company, environment=cfg.environment, is_deleted=False)
            rows.append(
                {
                    "company_id": str(cfg.company_id),
                    "company_name": cfg.company.legal_name,
                    "nit": cfg.company.nit,
                    "environment": cfg.environment,
                    "mailbox_address": cfg.mailbox_address,
                    "mailbox_provisioned": cfg.mailbox_provisioned,
                    "has_event_numbering": bool(cfg.active_event_numbering_id),
                    "send_events_auto": cfg.send_events_auto,
                    "last_plan_status": cfg.last_plan_status,
                    "documents_count": docs_qs.count(),
                    "requires_attention_count": docs_qs.filter(
                        radian_state=RadianDocument.STATE_REQUIRES_ATTENTION
                    ).count(),
                }
            )
        return Response(
            {
                "totals": {
                    "companies": Company.objects.filter(archived_at__isnull=True).count(),
                    "configured": len(rows),
                    "total_documents": RadianDocument.objects.filter(is_deleted=False).count(),
                    "pending_events": RadianEvent.objects.filter(
                        status__in=[RadianEvent.STATUS_PENDING, RadianEvent.STATUS_PROCESSING, RadianEvent.STATUS_UNKNOWN]
                    ).count(),
                },
                "companies": rows,
            }
        )


class RadianReceptionsExportZipView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        from .services.matias_client import call_matias_radian

        try:
            res = call_matias_radian(
                company,
                "/events/document-receptions/export-zip",
                method="POST",
                payload=request.data if isinstance(request.data, dict) else {},
                timeout=30,
            )
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response(res.get("data") or {}, status=res.get("status_code") or 200)


class RadianReceptionsExportZipStatusView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, export_id):
        company, _, _ = resolve_portal_company(request)
        from .services.matias_client import call_matias_radian

        try:
            res = call_matias_radian(
                company,
                f"/events/document-receptions/export-zip/{export_id}",
                method="GET",
                timeout=20,
            )
        except RadianIntegrationError as exc:
            return _handle_radian_error(exc)
        return Response(res.get("data") or {}, status=res.get("status_code") or 200)
