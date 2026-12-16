from __future__ import annotations

from django.http import HttpResponse
from rest_framework import status
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.pos.models import PosShift
from apps.pos.print_services import build_shift_close_receipt_html, render_pos_receipt_pdf
from apps.pos.reports_services import (
    export_pos_reports,
    get_global_pos_supervision,
    get_pos_control_center,
    get_pos_reports,
    get_pos_shift_detail,
    get_pos_smart_recovery_summary,
)
from apps.pos.services import PosError, get_or_create_pos_config
from apps.tenants.portal_access import TenantUser, resolve_portal_company


class PosControlCenterView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        return Response(get_pos_control_center(company))


class PosShiftDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, shift_id):
        company, _, _ = resolve_portal_company(request)
        try:
            return Response(get_pos_shift_detail(company, str(shift_id), request.user))
        except PosError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)


class PosShiftCloseReceiptHtmlView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, shift_id):
        company, _, _ = resolve_portal_company(request)
        shift = (
            PosShift.objects.select_related("company", "register", "register__establishment", "cashier", "authorized_by")
            .filter(id=shift_id, company=company, environment=company.environment)
            .first()
        )
        if not shift:
            return Response({"detail": "Turno POS no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        html = build_shift_close_receipt_html(shift, paper_size=request.query_params.get("paper_size") or None)
        return HttpResponse(html, content_type="text/html; charset=utf-8")


class PosShiftCloseReceiptPdfView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, shift_id):
        company, _, _ = resolve_portal_company(request)
        shift = (
            PosShift.objects.select_related("company", "register", "register__establishment", "cashier", "authorized_by")
            .filter(id=shift_id, company=company, environment=company.environment)
            .first()
        )
        if not shift:
            return Response({"detail": "Turno POS no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        cfg = get_or_create_pos_config(company)
        paper = request.query_params.get("paper_size") or cfg.print_paper_size
        html = build_shift_close_receipt_html(shift, paper_size=paper)
        try:
            pdf_bytes = render_pos_receipt_pdf(html, paper_size=paper)
        except PosError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        fname = f"cierre_{shift.shift_number or shift.id}_{paper}.pdf"
        resp = HttpResponse(pdf_bytes, content_type="application/pdf")
        resp["Content-Disposition"] = f'inline; filename="{fname}"'
        return resp


class PosReportsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        return Response(get_pos_reports(company, request.query_params))


class PosReportsExportView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, role = resolve_portal_company(request)
        if role not in {TenantUser.Role.OWNER, TenantUser.Role.ADMIN, TenantUser.Role.ACCOUNTANT}:
            if not getattr(request.user, "is_superuser", False):
                return Response(
                    {"detail": "No tienes permisos para exportar reportes POS."},
                    status=status.HTTP_403_FORBIDDEN,
                )
        fmt = str(request.query_params.get("export_format") or "csv").lower()
        if fmt not in {"csv", "xlsx", "pdf"}:
            fmt = "csv"
        content, ctype, fname = export_pos_reports(company, request.query_params, fmt=fmt)
        resp = HttpResponse(content, content_type=ctype)
        resp["Content-Disposition"] = f'attachment; filename="{fname}"'
        return resp


class PosSmartRecoveryView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        return Response(get_pos_smart_recovery_summary(company))


class PosGlobalSupervisionView(APIView):
    permission_classes = [IsAuthenticated, IsAdminUser]

    def get(self, request):
        return Response(get_global_pos_supervision())
