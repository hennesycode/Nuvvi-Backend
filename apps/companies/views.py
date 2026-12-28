import re
from urllib.parse import urlencode

from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import status
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.dian.models import MatiasConnection
from apps.dian.matias_service import get_connection
from apps.dian.views import IsSuperAdmin
from apps.accounts.models import User

from .models import Company, CompanySyncAttempt
from .serializers import CompanyCreateSerializer, CompanySerializer, CompanySettingSerializer, CompanyUpdateSerializer, fetch_catalogs
from .services import CompanyApplicationService, CompanyRestoreConfirmationRequired, CompanyValidationError, MatiasCompanyClient, has_valid_email_domain, normalize_email, normalize_nit, search_companies


def environment_from_request(request):
    value = request.data.get("environment") if hasattr(request, "data") else None
    value = value or request.query_params.get("environment")
    return value if value in dict(MatiasConnection.ENVIRONMENT_CHOICES) else MatiasConnection.ENVIRONMENT_SANDBOX


def validation_error_response(exc):
    return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


def sanitize_provider_data(value):
    """Mask secrets without truncating provider lists or hiding useful metadata."""
    sensitive = ("token", "authorization", "password", "passphrase", "private_key", "secret", "base64certificate", "certificate_data", "certificate_file", "p12", "pfx")
    if isinstance(value, dict):
        return {key: "***" if any(part in str(key).lower() for part in sensitive) else sanitize_provider_data(item) for key, item in value.items()}
    if isinstance(value, list):
        return [sanitize_provider_data(item) for item in value]
    return value


class CompanyListCreateView(APIView):
    permission_classes = [IsSuperAdmin]

    @extend_schema(operation_id="admin_companies_list", responses=CompanySerializer(many=True))
    def get(self, request):
        include_archived = (
            str(request.query_params.get("include_archived") or "").strip().lower() in ("true", "1", "yes")
            or request.query_params.get("local_status") == Company.LOCAL_ARCHIVED
            or request.query_params.get("provider_status") == "REMOTE_DISABLED"
        )
        base_qs = Company.objects.filter(is_platform_issuer=False)
        if not include_archived:
            base_qs = base_qs.filter(archived_at__isnull=True)
        queryset = search_companies(base_qs.prefetch_related("provider_links", "sync_attempts"), request.query_params)
        return Response(CompanySerializer(queryset, many=True, context={"environment": environment_from_request(request)}).data)

    @extend_schema(request=CompanyCreateSerializer, responses={201: CompanySerializer})
    def post(self, request):
        serializer = CompanyCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        try:
            service = CompanyApplicationService(user=request.user, request=request, environment=serializer.validated_data["environment"])
            company = service.create_company(data=serializer.validated_data, request_id=serializer.validated_data["request_id"])
        except CompanyRestoreConfirmationRequired as exc:
            return Response(exc.payload, status=status.HTTP_409_CONFLICT)
        except CompanyValidationError as exc:
            return validation_error_response(exc)
        return Response(CompanySerializer(company, context={"environment": serializer.validated_data["environment"]}).data, status=status.HTTP_201_CREATED)


class CompanyDetailView(APIView):
    permission_classes = [IsSuperAdmin]

    def get_object(self, pk):
        return get_object_or_404(Company.objects.prefetch_related("provider_links", "sync_attempts"), pk=pk)

    @extend_schema(operation_id="admin_companies_retrieve", responses=CompanySerializer)
    def get(self, request, pk):
        return Response(CompanySerializer(self.get_object(pk), context={"environment": environment_from_request(request)}).data)

    @extend_schema(request=CompanyUpdateSerializer, responses=CompanySerializer)
    def patch(self, request, pk):
        serializer = CompanyUpdateSerializer(data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        try:
            service = CompanyApplicationService(user=request.user, request=request, environment=serializer.validated_data.get("environment"))
            company = service.update_company(self.get_object(pk), data=serializer.validated_data)
        except CompanyValidationError as exc:
            return validation_error_response(exc)
        return Response(CompanySerializer(company, context={"environment": serializer.validated_data.get("environment", MatiasConnection.ENVIRONMENT_SANDBOX)}).data)


class CompanySyncView(APIView):
    permission_classes = [IsSuperAdmin]

    @extend_schema(request={"application/json": {"type": "object", "properties": {"environment": {"type": "string"}}}}, responses=CompanySerializer)
    def post(self, request, pk):
        try:
            service = CompanyApplicationService(user=request.user, request=request, environment=environment_from_request(request))
            company = service.sync_company(get_object_or_404(Company, pk=pk))
        except CompanyValidationError as exc:
            return validation_error_response(exc)
        return Response(CompanySerializer(company, context={"environment": environment_from_request(request)}).data)


class CompanyEnableProviderView(APIView):
    permission_classes = [IsSuperAdmin]

    @extend_schema(request={"application/json": {"type": "object", "properties": {"environment": {"type": "string"}}}}, responses=CompanySerializer)
    def post(self, request, pk):
        try:
            company = CompanyApplicationService(user=request.user, request=request, environment=environment_from_request(request)).provider_action(get_object_or_404(Company, pk=pk), action="ENABLE")
        except CompanyValidationError as exc:
            return validation_error_response(exc)
        return Response(CompanySerializer(company, context={"environment": environment_from_request(request)}).data)


class CompanyDisableProviderView(APIView):
    permission_classes = [IsSuperAdmin]

    @extend_schema(request={"application/json": {"type": "object", "properties": {"environment": {"type": "string"}}}}, responses=CompanySerializer)
    def post(self, request, pk):
        try:
            company = CompanyApplicationService(user=request.user, request=request, environment=environment_from_request(request)).provider_action(get_object_or_404(Company, pk=pk), action="DISABLE")
        except CompanyValidationError as exc:
            return validation_error_response(exc)
        return Response(CompanySerializer(company, context={"environment": environment_from_request(request)}).data)


class CompanyArchiveView(APIView):
    permission_classes = [IsSuperAdmin]

    @extend_schema(request={"application/json": {"type": "object", "properties": {"environment": {"type": "string"}}}}, responses=CompanySerializer)
    def post(self, request, pk):
        try:
            company = CompanyApplicationService(user=request.user, request=request, environment=environment_from_request(request)).archive_company(get_object_or_404(Company, pk=pk))
        except CompanyValidationError as exc:
            return validation_error_response(exc)
        return Response(CompanySerializer(company, context={"environment": environment_from_request(request)}).data)


class CompanyStatsView(APIView):
    permission_classes = [IsSuperAdmin]

    @extend_schema(responses={200: {}})
    def get(self, request, pk):
        try:
            data = CompanyApplicationService(user=request.user, request=request, environment=environment_from_request(request)).stats(get_object_or_404(Company, pk=pk))
        except CompanyValidationError as exc:
            return validation_error_response(exc)
        return Response(data)


class CompanySettingsView(APIView):
    permission_classes = [IsSuperAdmin]

    @extend_schema(responses={200: {}})
    def get(self, request, pk):
        try:
            data = CompanyApplicationService(user=request.user, request=request, environment=environment_from_request(request)).settings(get_object_or_404(Company, pk=pk))
        except CompanyValidationError as exc:
            return validation_error_response(exc)
        return Response(data)

    @extend_schema(request=CompanySettingSerializer, responses={200: {}})
    def put(self, request, pk):
        serializer = CompanySettingSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        try:
            data = CompanyApplicationService(user=request.user, request=request, environment=serializer.validated_data["environment"]).update_setting(get_object_or_404(Company, pk=pk), setting_id=serializer.validated_data["setting_id"], value=serializer.validated_data["setting_value"])
        except CompanyValidationError as exc:
            return validation_error_response(exc)
        return Response(data)


class CompanyDianConfigurationView(APIView):
    """Narrow proxy for documented MATIAS per-customer DIAN setup endpoints."""
    permission_classes = [IsSuperAdmin]
    resources = {"software", "resolutions", "numbering-range", "certificate"}

    def dispatch_matias(self, request, company, resource):
        environment = environment_from_request(request)
        link = company.provider_links.filter(provider="MATIAS", environment=environment).first()
        if not link or not link.matias_client_uuid or not link.enabled_in_provider:
            return Response({"detail": "La empresa debe estar registrada y habilitada en MATIAS para este ambiente."}, status=400)
        client = MatiasCompanyClient(get_connection(environment))
        if resource not in self.resources:
            return Response({"detail": "Recurso DIAN no permitido."}, status=400)
        params = {"client_uuid": link.matias_client_uuid}
        if resource == "numbering-range":
            params.update({k: v for k, v in request.query_params.items() if k in {"type_id", "sync"}})
        elif resource == "software":
            params.update({k: v for k, v in request.query_params.items() if k == "uid"})
        body = request.data if isinstance(request.data, dict) else {}
        item_id = body.get("id") or request.query_params.get("id")
        action = body.get("action") or request.query_params.get("action")
        if item_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", str(item_id)):
            return Response({"detail": "El identificador de MATIAS no es válido."}, status=400)
        if resource == "software" and action == "run-test" and not str(body.get("software_id", "")).isdigit():
            return Response({"detail": "software_id debe ser el identificador numérico de un software DIAN."}, status=400)
        if resource == "software" and action == "run-test":
            endpoint, method = "/document/run-test", "POST"
            payload = {"software_id": body.get("software_id")}
        elif resource == "software" and action == "test-set":
            endpoint, method, payload = f"/software/test/{item_id}", "GET", None
        elif resource == "certificate" and action in {"upload", "renew"}:
            if action == "renew" and not item_id:
                return Response({"detail": "El ID del certificado activo es obligatorio para renovarlo."}, status=400)
            endpoint = f"/certificate/{item_id}" if action == "renew" else "/certificate"
            method = "PUT" if action == "renew" else "POST"
            payload = {key: body[key] for key in ("certificate", "password", "description") if key in body}
            if not payload.get("certificate") or not payload.get("password"):
                return Response({"detail": "Selecciona el certificado .p12/.pfx e ingresa su contraseña."}, status=400)
            if not isinstance(payload["certificate"], str) or not payload["certificate"].startswith("data:application/x-pkcs12;base64,"):
                return Response({"detail": "El certificado debe enviarse codificado como PKCS#12 (.p12/.pfx)."}, status=400)
            if len(payload["certificate"]) > 14_000_000:
                return Response({"detail": "El certificado supera el límite de carga permitido por NUVVI."}, status=400)
        elif resource == "certificate" and action == "expiration":
            dni = body.get("dni") or company.nit
            endpoint, method, payload = f"/certificate/expiration/{dni}", "GET", None
        else:
            suffix = f"/{item_id}" if item_id else ""
            method = request.method
            endpoint = f"/{resource}{suffix}"
            payload = {key: value for key, value in body.items() if key not in {"environment", "action", "id", "resource"}}
        response = client._request(f"{endpoint}?{urlencode(params)}", method=method, payload=payload)
        CompanySyncAttempt.objects.create(
            company=company, operation=f"DIAN_{action or method}_{resource}"[:40],
            http_method=method, endpoint=endpoint, http_status=response.get("status_code") or None,
            successful=response["ok"], error_code=str(response.get("error_type") or "")[:50],
            error_message=(response.get("error") or "")[:2000],
            response_time_ms=response.get("response_time_ms"), created_by=request.user,
        )
        if not response["ok"]:
            return Response({"detail": response.get("error") or "MATIAS rechazó la solicitud.", "provider": sanitize_provider_data(response.get("data", {}))}, status=response.get("status_code") or 502)
        return Response(sanitize_provider_data(response.get("data", {})), status=response.get("status_code") or 200)

    @extend_schema(responses={200: {}})
    def get(self, request, pk):
        resource = request.query_params.get("resource", "")
        return self.dispatch_matias(request, get_object_or_404(Company, pk=pk), resource)

    @extend_schema(request={"application/json": {"type": "object", "additionalProperties": True}}, responses={200: {}})
    def post(self, request, pk):
        return self.dispatch_matias(request, get_object_or_404(Company, pk=pk), str(request.data.get("resource", "")))

    @extend_schema(request={"application/json": {"type": "object", "additionalProperties": True}}, responses={200: {}})
    def put(self, request, pk):
        return self.dispatch_matias(request, get_object_or_404(Company, pk=pk), str(request.data.get("resource", "")))

    @extend_schema(responses={200: {}})
    def delete(self, request, pk):
        return self.dispatch_matias(request, get_object_or_404(Company, pk=pk), request.query_params.get("resource", ""))


class CompanyProviderSyncStatusView(APIView):
    permission_classes = [IsSuperAdmin]

    @extend_schema(responses=inline_serializer(name="CompanyProviderSyncStatus", fields={
        "environment": serializers.CharField(), "connection_status": serializers.CharField(),
        "operational_status": serializers.CharField(), "linked_companies_count": serializers.IntegerField(),
        "ready": serializers.BooleanField(),
    }))
    def get(self, request):
        connection = MatiasConnection.objects.filter(environment=environment_from_request(request)).first()
        return Response({
            "environment": environment_from_request(request),
            "connection_status": connection.connection_status if connection else "NOT_CONFIGURED",
            "operational_status": connection.operational_status if connection else "PAT_REQUIRED",
            "linked_companies_count": connection.linked_companies_count if connection else 0,
            "ready": bool(connection and connection.operational_status == MatiasConnection.OP_READY),
        })


class CompanyIdentityCheckView(APIView):
    permission_classes = [IsSuperAdmin]

    @extend_schema(responses=inline_serializer(name="CompanyIdentityCheck", fields={
        "nit_exists": serializers.BooleanField(), "email_exists": serializers.BooleanField(),
        "email_domain_valid": serializers.BooleanField(),
    }))
    def get(self, request):
        environment = environment_from_request(request)
        nit = normalize_nit(request.query_params.get("nit"))
        email = normalize_email(request.query_params.get("email"))
        retry_id = str(request.query_params.get("request_id") or "")
        retry_attempt = CompanySyncAttempt.objects.filter(request_identifier=retry_id, operation="CREATE", company__isnull=False).select_related("company").first() if retry_id else None
        retry_company = retry_attempt.company if retry_attempt and retry_attempt.company.environment == environment and retry_attempt.company.nit == nit and retry_attempt.company.email.lower() == email else None
        companies_by_nit = Company.objects.filter(environment=environment, nit=nit, archived_at__isnull=True) if nit else Company.objects.none()
        companies_by_email = Company.objects.filter(environment=environment, email__iexact=email, archived_at__isnull=True) if email else Company.objects.none()
        archived_owner_ids = list(
            Company.objects.filter(environment=environment, archived_at__isnull=False)
            .filter((Q(nit=nit) if nit else Q(pk__isnull=True)) | (Q(email__iexact=email) if email else Q(pk__isnull=True)))
            .values_list("owner_user_id", flat=True)
        ) if (nit or email) else []
        users_by_email = User.objects.filter(email__iexact=email) if email else User.objects.none()
        if archived_owner_ids:
            users_by_email = users_by_email.exclude(pk__in=[uid for uid in archived_owner_ids if uid])
        if retry_company:
            companies_by_nit = companies_by_nit.exclude(pk=retry_company.pk)
            companies_by_email = companies_by_email.exclude(pk=retry_company.pk)
            if retry_company.owner_user_id:
                users_by_email = users_by_email.exclude(pk=retry_company.owner_user_id)
        nit_exists = bool(nit and companies_by_nit.exists())
        email_exists = bool(email and (companies_by_email.exists() or users_by_email.exists()))
        email_domain_valid = has_valid_email_domain(email) if email else True
        return Response({"nit_exists": nit_exists, "email_exists": email_exists, "email_domain_valid": email_domain_valid})


class CompanyReconcileView(APIView):
    permission_classes = [IsSuperAdmin]

    @extend_schema(request={"application/json": {"type": "object", "properties": {"environment": {"type": "string"}}}},
                   responses=inline_serializer(name="CompanyReconcileResult", fields={
                       "remote_count": serializers.IntegerField(), "imported": serializers.IntegerField(),
                       "updated": serializers.IntegerField(), "archived": serializers.IntegerField(),
                       "skipped": serializers.IntegerField(),
                   }))
    def post(self, request):
        service = CompanyApplicationService(user=request.user, request=request, environment=environment_from_request(request))
        try:
            service.ensure_ready()
            result = service.synchronize_remote_companies()
        except CompanyValidationError as exc:
            return validation_error_response(exc)
        return Response(result)


class CompanyCatalogsView(APIView):
    permission_classes = [IsSuperAdmin]

    @extend_schema(responses={200: {"type": "object", "additionalProperties": {"type": "array", "items": {}}}})
    def get(self, request):
        return Response(fetch_catalogs(environment_from_request(request)))


class CompanyImpersonateView(APIView):
    """Permite únicamente al superadministrador abrir una sesión temporal en modo vista del cliente."""

    permission_classes = [IsSuperAdmin]

    def post(self, request, pk):
        from datetime import timedelta

        from rest_framework_simplejwt.tokens import AccessToken

        from apps.accounts.serializers import UserSerializer
        from apps.audit.models import AuditLog
        from apps.audit.services import write_audit_log
        from apps.tenants.models import TenantUser

        # Prohibir impersonación anidada.
        auth = getattr(request, "auth", None)
        if auth and getattr(auth, "get", None) and auth.get("impersonating"):
            return Response(
                {
                    "code": "nested_impersonation_denied",
                    "detail": "Ya estás dentro del modo vista de un cliente. Vuelve primero a tu cuenta de administrador.",
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        company = get_object_or_404(
            Company.objects.select_related("tenant", "owner_user").filter(is_platform_issuer=False),
            pk=pk,
        )
        if company.archived_at or company.local_status == Company.LOCAL_ARCHIVED:
            return Response(
                {
                    "code": "company_archived",
                    "detail": "No puedes acceder a la vista de un cliente archivado. Restáuralo primero.",
                },
                status=status.HTTP_409_CONFLICT,
            )
        if not company.tenant_id:
            return Response(
                {
                    "code": "no_tenant",
                    "detail": "Este cliente aún no tiene una cuenta comercial asociada para abrir el portal.",
                },
                status=status.HTTP_409_CONFLICT,
            )

        target_user = None
        if (
            company.owner_user
            and company.owner_user.is_active
            and not company.owner_user.is_superuser
            and company.owner_user.admin_role != User.ROLE_SUPERADMIN
        ):
            target_user = company.owner_user
        else:
            role_order = {
                TenantUser.Role.OWNER: 0,
                TenantUser.Role.ADMIN: 1,
            }
            memberships = list(
                TenantUser.objects.select_related("user")
                .filter(tenant_id=company.tenant_id, is_active=True, user__is_active=True)
                .exclude(user__is_superuser=True)
                .exclude(user__admin_role=User.ROLE_SUPERADMIN)
            )
            memberships.sort(key=lambda m: (role_order.get(m.role, 9), m.id))
            if memberships:
                target_user = memberships[0].user

        if target_user is None:
            return Response(
                {
                    "code": "no_client_user",
                    "detail": "Este cliente aún no tiene un usuario vinculado para ingresar al portal empresarial.",
                },
                status=status.HTTP_409_CONFLICT,
            )

        lifetime = timedelta(minutes=60)
        token = AccessToken.for_user(target_user)
        token.set_exp(lifetime=lifetime)
        token["impersonating"] = True
        token["impersonated_by_id"] = request.user.id
        token["impersonated_by_email"] = request.user.email
        token["impersonated_by_name"] = request.user.full_name or request.user.email
        token["impersonated_company_id"] = str(company.id)
        token["impersonated_company_name"] = company.legal_name
        token["impersonated_company_nit"] = company.nit

        impersonation_info = {
            "active": True,
            "company_id": str(company.id),
            "company_name": company.legal_name,
            "company_nit": company.nit,
            "impersonated_by_id": request.user.id,
            "impersonated_by_email": request.user.email,
            "impersonated_by_name": request.user.full_name or request.user.email,
        }

        write_audit_log(
            request=request,
            actor=request.user,
            tenant=company.tenant,
            action="impersonacion_cliente_iniciada",
            entity="companies.Company",
            entity_id=None,
            status=AuditLog.STATUS_SUCCESS,
            message=f"Superadministrador inició modo vista del cliente: {company.legal_name}.",
            metadata={
                "company_id": str(company.id),
                "company_name": company.legal_name,
                "company_nit": company.nit,
                "target_user_id": target_user.id,
                "target_user_email": target_user.email,
                "expires_in_seconds": int(lifetime.total_seconds()),
            },
        )

        user_payload = UserSerializer(target_user).data
        user_payload["must_change_password"] = False
        user_payload["impersonation"] = impersonation_info

        return Response(
            {
                "access": str(token),
                "expires_in": int(lifetime.total_seconds()),
                "company": {
                    "id": str(company.id),
                    "legal_name": company.legal_name,
                    "nit": company.nit,
                    "email": company.email,
                },
                "target_user": user_payload,
                "impersonation": impersonation_info,
            },
            status=status.HTTP_200_OK,
        )
