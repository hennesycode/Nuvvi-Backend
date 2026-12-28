import uuid

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, BasePermission
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from .models import Lead, LeadActivity
from .services import find_reusable_open_lead
from .serializers import (
    LeadAdminUpdateSerializer,
    LeadAssigneeSerializer,
    LeadDetailSerializer,
    LeadListSerializer,
    LeadNoteCreateSerializer,
    PublicLeadCaptureSerializer,
)

User = get_user_model()


class LeadCaptureThrottle(AnonRateThrottle):
    rate = "120/hour"


class IsInternalLeadManager(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and user.is_active
            and (user.is_superuser or user.admin_role in ("superadmin", "finance", "support"))
        )


def _client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()[:45]
    return request.META.get("REMOTE_ADDR")


class LeadPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class PublicLeadCaptureView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [LeadCaptureThrottle]

    @transaction.atomic
    def post(self, request):
        serializer = PublicLeadCaptureSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        token = data.get("session_token") or uuid.uuid4()
        lead = Lead.objects.select_for_update().filter(session_token=token).first()
        if lead is None:
            # If the same person restarts /comenzar on another tab/device, reuse their open lead instead of duplicating
            lead = find_reusable_open_lead(
                email=data.get("email") or "",
                document_number=data.get("document_number") or "",
                phone=data.get("phone") or "",
            )
        created = False

        now = timezone.now()
        incoming_stage = data.get("funnel_stage")

        if lead is None:
            lead = Lead(
                session_token=token,
                source=(data.get("source") or "comenzar").strip() or "comenzar",
                source_path=(data.get("source_path") or "").strip(),
                funnel_stage=incoming_stage or Lead.FunnelStage.STEP_1,
                client_ip=_client_ip(request),
                last_activity_at=now,
            )
            created = True

        # Update non-empty fields without erasing previously captured details
        simple_text_fields = (
            "first_name",
            "last_name",
            "phone",
            "email",
            "person_type",
            "company_name",
            "document_type",
            "document_number",
            "verification_digit",
            "doc_volume",
            "payroll_size",
            "preferred_plan_id",
            "billing_cycle",
            "source_path",
        )
        for field in simple_text_fields:
            if field in data:
                val = data[field]
                if val or not getattr(lead, field):
                    setattr(lead, field, val)

        if "source" in data and data["source"] and created:
            lead.source = data["source"]

        if data.get("accepted_terms"):
            lead.accepted_terms = True
        if data.get("accepted_privacy"):
            lead.accepted_privacy = True
        if lead.accepted_terms and lead.accepted_privacy and not lead.consented_at:
            lead.consented_at = now

        if "modules" in data and data["modules"]:
            lead.modules = data["modules"]

        if "recommended_offer" in data and data["recommended_offer"]:
            lead.recommended_offer = data["recommended_offer"]

        if "selected_offer" in data and data["selected_offer"]:
            lead.selected_offer = data["selected_offer"]

        if "extra_data" in data and data["extra_data"]:
            merged = dict(lead.extra_data or {})
            merged.update(data["extra_data"])
            lead.extra_data = merged

        # Never downgrade funnel_stage when user navigates backwards to edit data
        previous_stage = lead.funnel_stage
        stage_advanced = False
        if incoming_stage:
            prev_rank = Lead.STAGE_ORDER.get(previous_stage, 0)
            next_rank = Lead.STAGE_ORDER.get(incoming_stage, 0)
            if next_rank > prev_rank:
                lead.funnel_stage = incoming_stage
                stage_advanced = True

        lead.last_activity_at = now
        lead.save()

        if created:
            LeadActivity.objects.create(
                lead=lead,
                activity_type=LeadActivity.ActivityType.CAPTURED,
                description=f"Prospecto capturado desde '{lead.source}' ({lead.get_funnel_stage_display()}).",
                metadata={"source": lead.source, "funnel_stage": lead.funnel_stage},
            )
        elif stage_advanced:
            LeadActivity.objects.create(
                lead=lead,
                activity_type=LeadActivity.ActivityType.STAGE_UPDATED,
                description=f"Avanzó a {lead.get_funnel_stage_display()}.",
                metadata={"from": previous_stage, "to": lead.funnel_stage},
            )

        return Response(
            {
                "session_token": str(lead.session_token),
                "funnel_stage": lead.funnel_stage,
                "updated": not created,
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class LeadAdminViewSet(viewsets.ModelViewSet):
    permission_classes = [IsInternalLeadManager]
    pagination_class = LeadPagination
    http_method_names = ["get", "patch", "post", "delete", "head", "options"]

    def get_queryset(self):
        queryset = (
            Lead.objects.select_related("assigned_to")
            .annotate(activity_count=Count("activities"))
            .order_by("-last_activity_at", "-created_at")
        )
        params = self.request.query_params
        search = (params.get("search") or "").strip()
        if search:
            queryset = queryset.filter(
                Q(first_name__icontains=search)
                | Q(last_name__icontains=search)
                | Q(email__icontains=search)
                | Q(phone__icontains=search)
                | Q(company_name__icontains=search)
                | Q(document_number__icontains=search)
            )
        status_filter = (params.get("status") or "").strip()
        include_converted = str(params.get("include_converted") or "").strip().lower() in ("true", "1", "yes")
        if status_filter == "open":
            queryset = queryset.exclude(status=Lead.Status.CONVERTED)
        elif status_filter:
            queryset = queryset.filter(status=status_filter)
        elif self.action == "list" and not include_converted:
            # Los prospectos que ya pagaron y fueron convertidos a clientes salen del listado pendiente.
            queryset = queryset.exclude(status=Lead.Status.CONVERTED)

        stage_filter = (params.get("funnel_stage") or "").strip()
        if stage_filter:
            queryset = queryset.filter(funnel_stage=stage_filter)

        source_filter = (params.get("source") or "").strip()
        if source_filter:
            queryset = queryset.filter(source=source_filter)

        assigned_filter = (params.get("assigned_to") or "").strip()
        if assigned_filter == "unassigned":
            queryset = queryset.filter(assigned_to__isnull=True)
        elif assigned_filter.isdigit():
            queryset = queryset.filter(assigned_to_id=int(assigned_filter))

        return queryset

    def get_serializer_class(self):
        if self.action == "retrieve":
            return LeadDetailSerializer
        if self.action in ("partial_update", "update"):
            return LeadAdminUpdateSerializer
        return LeadListSerializer

    @transaction.atomic
    def partial_update(self, request, *args, **kwargs):
        lead = self.get_object()
        old_status = lead.status
        old_status_label = lead.get_status_display()
        old_assignee_id = lead.assigned_to_id

        serializer = LeadAdminUpdateSerializer(lead, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        lead = serializer.save()

        if lead.status != old_status:
            LeadActivity.objects.create(
                lead=lead,
                actor=request.user,
                activity_type=LeadActivity.ActivityType.STATUS_CHANGED,
                description=f"Estado actualizado de '{old_status_label}' a '{lead.get_status_display()}'.",
                metadata={"from": old_status, "to": lead.status},
            )
        if lead.assigned_to_id != old_assignee_id:
            target = (
                lead.assigned_to.full_name or lead.assigned_to.email
                if lead.assigned_to
                else "Sin asignar"
            )
            LeadActivity.objects.create(
                lead=lead,
                actor=request.user,
                activity_type=LeadActivity.ActivityType.ASSIGNED,
                description=f"Responsable asignado: {target}.",
                metadata={"assigned_to": lead.assigned_to_id},
            )

        lead = Lead.objects.select_related("assigned_to").prefetch_related("activities__actor").annotate(
            activity_count=Count("activities")
        ).get(pk=lead.pk)
        return Response(LeadDetailSerializer(lead).data)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        from apps.audit.models import AuditLog
        from apps.audit.services import write_audit_log

        lead = Lead.objects.select_for_update().filter(pk=kwargs["pk"]).first()
        if lead is None:
            return Response({"detail": "Prospecto no encontrado."}, status=status.HTTP_404_NOT_FOUND)

        lead_id = str(lead.id)
        display_name = lead.company_name or lead.full_name or lead.email or lead_id
        metadata = {
            "lead_id": lead_id,
            "full_name": lead.full_name,
            "company_name": lead.company_name,
            "email": lead.email,
            "source": lead.source,
            "status": lead.status,
            "funnel_stage": lead.funnel_stage,
            "activities_count": lead.activities.count(),
            "had_checkout_orders": lead.checkout_orders.exists(),
        }
        # CheckoutOrder.lead uses SET_NULL so payment orders remain intact; LeadActivity cascades.
        lead.delete()
        write_audit_log(
            request=request,
            actor=request.user,
            action="prospecto_eliminado",
            entity="leads.Lead",
            entity_id=None,
            status=AuditLog.STATUS_SUCCESS,
            message=f"Prospecto '{display_name}' eliminado desde administración.",
            metadata=metadata,
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"], url_path="notes")
    @transaction.atomic
    def add_note(self, request, pk=None):
        lead = self.get_object()
        serializer = LeadNoteCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        LeadActivity.objects.create(
            lead=lead,
            actor=request.user,
            activity_type=data["activity_type"],
            description=data["description"],
        )

        update_fields = ["updated_at"]
        if "status" in data and data["status"] != lead.status:
            old_label = lead.get_status_display()
            old_status = lead.status
            lead.status = data["status"]
            update_fields.append("status")
            LeadActivity.objects.create(
                lead=lead,
                actor=request.user,
                activity_type=LeadActivity.ActivityType.STATUS_CHANGED,
                description=f"Estado actualizado de '{old_label}' a '{lead.get_status_display()}'.",
                metadata={"from": old_status, "to": lead.status},
            )
        if "next_followup_at" in data:
            lead.next_followup_at = data["next_followup_at"]
            update_fields.append("next_followup_at")

        lead.save(update_fields=update_fields)
        lead = Lead.objects.select_related("assigned_to").prefetch_related("activities__actor").annotate(
            activity_count=Count("activities")
        ).get(pk=lead.pk)
        return Response(LeadDetailSerializer(lead).data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=["get"], url_path="summary")
    def summary(self, request):
        base = Lead.objects.all()
        today_start = timezone.localtime(timezone.now()).replace(hour=0, minute=0, second=0, microsecond=0)
        by_status = {row["status"]: row["total"] for row in base.values("status").annotate(total=Count("id"))}
        by_stage = {row["funnel_stage"]: row["total"] for row in base.values("funnel_stage").annotate(total=Count("id"))}
        sources = list(base.values_list("source", flat=True).distinct().order_by("source"))
        return Response(
            {
                "total": base.count(),
                "today": base.filter(created_at__gte=today_start).count(),
                "by_status": {
                    choice.value: by_status.get(choice.value, 0) for choice in Lead.Status
                },
                "by_stage": {
                    choice.value: by_stage.get(choice.value, 0) for choice in Lead.FunnelStage
                },
                "sources": sources,
            }
        )

    @action(detail=False, methods=["get"], url_path="assignees")
    def assignees(self, request):
        team = User.objects.filter(
            is_active=True,
        ).filter(
            Q(is_superuser=True) | Q(admin_role__in=("superadmin", "finance", "support"))
        ).order_by("full_name", "email")
        return Response(LeadAssigneeSerializer(team, many=True).data)
