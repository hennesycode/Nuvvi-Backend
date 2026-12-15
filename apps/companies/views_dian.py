"""Vistas del asistente de habilitación DIAN (portal empresarial) y control global administrativo."""
from __future__ import annotations

from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.dian.views import IsSuperAdmin
from apps.tenants.portal_access import resolve_portal_company

from .dian_onboarding import (
    DianOnboardingError,
    authorize_commercial_production,
    evaluate_company_readiness,
    poll_dian_habilitation,
    save_dian_software,
    start_dian_habilitation,
    sync_dian_status,
    upload_dian_certificate,
)
from .models import Company

DIAN_PORTAL_READ_ROLES = {"owner", "admin", "accountant", "operator"}
DIAN_PORTAL_WRITE_ROLES = {"owner", "admin"}


def _handle_err(exc: DianOnboardingError):
    return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)


class PortalDianOnboardingView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, member, _actor = resolve_portal_company(
            request, require_explicit=False, allowed_roles=DIAN_PORTAL_READ_ROLES
        )
        data = evaluate_company_readiness(company)
        data["can_manage"] = bool(member and member.role in DIAN_PORTAL_WRITE_ROLES) or bool(
            request.user.is_superuser
        )
        return Response(data)


class PortalDianSyncView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _member, _role = resolve_portal_company(
            request, require_explicit=False, allowed_roles=DIAN_PORTAL_WRITE_ROLES
        )
        try:
            return Response(sync_dian_status(company, actor=request.user))
        except DianOnboardingError as exc:
            return _handle_err(exc)


class PortalDianSoftwareView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _member, _role = resolve_portal_company(
            request, require_explicit=False, allowed_roles=DIAN_PORTAL_WRITE_ROLES
        )
        try:
            return Response(save_dian_software(company, request.data if isinstance(request.data, dict) else {}, actor=request.user))
        except DianOnboardingError as exc:
            return _handle_err(exc)


class PortalDianCertificateView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        company, _member, _role = resolve_portal_company(
            request, require_explicit=False, allowed_roles=DIAN_PORTAL_WRITE_ROLES
        )
        file_obj = request.FILES.get("certificate")
        password = str(request.data.get("password") or "")
        description = str(request.data.get("description") or "")
        try:
            return Response(upload_dian_certificate(company, file_obj, password, description, actor=request.user))
        except DianOnboardingError as exc:
            return _handle_err(exc)


class PortalDianRunTestView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def post(self, request):
        company, _member, _role = resolve_portal_company(
            request, require_explicit=False, allowed_roles=DIAN_PORTAL_WRITE_ROLES
        )
        confirm = bool((request.data or {}).get("confirm"))
        try:
            return Response(start_dian_habilitation(company, actor=request.user, confirm=confirm), status=status.HTTP_202_ACCEPTED)
        except DianOnboardingError as exc:
            return _handle_err(exc)


class PortalDianTestStatusView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _member, _role = resolve_portal_company(
            request, require_explicit=False, allowed_roles=DIAN_PORTAL_READ_ROLES
        )
        try:
            return Response(poll_dian_habilitation(company, actor=request.user))
        except DianOnboardingError as exc:
            return _handle_err(exc)


class PortalDianResolutionsSyncView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _member, _actor = resolve_portal_company(
            request, require_explicit=False, allowed_roles=DIAN_PORTAL_WRITE_ROLES
        )
        from apps.invoicing.fiscal import sync_resolutions

        sync_resolutions(company)
        return Response(evaluate_company_readiness(company))


class AdminDianOverviewView(APIView):
    permission_classes = [IsSuperAdmin]

    def get(self, request):
        env_filter = (request.query_params.get("environment") or "").strip()
        search = (request.query_params.get("search") or "").strip().lower()
        qs = Company.objects.exclude(local_status=Company.LOCAL_ARCHIVED).order_by("legal_name")
        if env_filter in ("sandbox", "production"):
            qs = qs.filter(environment=env_filter)

        rows = []
        counts = {"operational": 0, "habilitating": 0, "configuring": 0, "attention": 0}
        for company in qs[:200]:
            if search and search not in company.legal_name.lower() and search not in company.nit.lower():
                continue
            r = evaluate_company_readiness(company)
            cert_status = r["certificate"]["status"]
            stage = r["profile"]["onboarding_stage"]
            if cert_status == "expired" or stage in ("failed", "requires_attention", "uncertain"):
                overall = "attention"
                counts["attention"] += 1
            elif r["production_ready"]:
                overall = "operational"
                counts["operational"] += 1
            elif stage in ("testing", "ready_for_test", "habilitated"):
                overall = "habilitating"
                counts["habilitating"] += 1
            else:
                overall = "configuring"
                counts["configuring"] += 1

            rows.append(
                {
                    "company_id": r["company_id"],
                    "company_name": r["company_name"],
                    "nit": r["nit"],
                    "environment": r["environment"],
                    "matias_linked": r["matias_linked"],
                    "matias_connected": r["matias_connected"],
                    "certificate": r["certificate"],
                    "software_id": r["profile"]["software_id"],
                    "onboarding_stage": stage,
                    "numbering_count": r["numbering"]["active_invoice_count"],
                    "quota": r["quota"],
                    "technical_ready": r["technical_ready"],
                    "production_ready": r["production_ready"],
                    "commercial_production_authorized": r["profile"]["commercial_production_authorized"],
                    "last_synced_at": r["profile"]["last_synced_at"],
                    "overall_status": overall,
                    "progress_done": r["progress_done"],
                    "progress_total": r["progress_total"],
                    "missing_requirements": r["missing_requirements"],
                }
            )
        return Response({"summary": counts, "results": rows})


class AdminDianCompanyReadinessView(APIView):
    permission_classes = [IsSuperAdmin]

    def get(self, request, pk):
        company = get_object_or_404(Company, pk=pk)
        return Response(evaluate_company_readiness(company))


class AdminDianAuthorizeView(APIView):
    permission_classes = [IsSuperAdmin]

    def post(self, request, pk):
        company = get_object_or_404(Company, pk=pk)
        authorize = bool((request.data or {}).get("authorize"))
        try:
            return Response(authorize_commercial_production(company, request.user, authorize=authorize))
        except DianOnboardingError as exc:
            return _handle_err(exc)
