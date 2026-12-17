from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.audit.models import AuditLog
from apps.audit.services import write_audit_log
from apps.tenants.models import TenantUser
from apps.tenants.portal_access import resolve_portal_company

from .models import ApiKey, WebhookEndpoint
from .serializers import (
    ApiKeyCreateSerializer,
    ApiKeySerializer,
    WebhookDeliverySerializer,
    WebhookEndpointCreateSerializer,
    WebhookEndpointSerializer,
)
from .webhook_service import WEBHOOK_EVENT_CATALOG, deliver_to_endpoint

API_KEY_ADMIN_ROLES = {TenantUser.Role.OWNER, TenantUser.Role.ADMIN}


def _resolve_api_key_company(request):
    return resolve_portal_company(
        request,
        allowed_roles=API_KEY_ADMIN_ROLES,
        require_explicit=True,
        denied_message="Solo el administrador principal puede gestionar las API Keys.",
    )


def _get_company_api_key(company, key_id) -> ApiKey:
    return get_object_or_404(
        ApiKey.objects.select_related("created_by"),
        pk=key_id,
        tenant_id=company.tenant_id,
        company=company,
    )


class ApiKeyListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = _resolve_api_key_company(request)
        keys = ApiKey.objects.select_related("created_by").filter(
            tenant_id=company.tenant_id,
            company=company,
        )
        return Response({"results": ApiKeySerializer(keys, many=True).data})

    def post(self, request):
        company, _, _ = _resolve_api_key_company(request)
        serializer = ApiKeyCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        name = serializer.validated_data["name"]

        if ApiKey.objects.filter(
            tenant_id=company.tenant_id,
            company=company,
            name__iexact=name,
        ).exists():
            return Response(
                {"detail": "Ya existe una API Key con ese nombre en esta empresa.", "name": ["Ya existe una API Key con ese nombre."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        public_key = ApiKey.generate_public_key()
        raw_secret, prefix, last4, hashed = ApiKey.generate_secret_bundle()

        with transaction.atomic():
            api_key = ApiKey.objects.create(
                tenant_id=company.tenant_id,
                company=company,
                created_by=request.user,
                name=name,
                public_key=public_key,
                key_prefix=prefix,
                secret_last4=last4,
                hashed_key=hashed,
                status=ApiKey.Status.ACTIVE,
                is_active=True,
            )

        write_audit_log(
            request=request,
            actor=request.user,
            tenant=company.tenant,
            action="api_key_created",
            entity="ApiKey",
            entity_id=None,
            status=AuditLog.STATUS_SUCCESS,
            message=f"API Key '{api_key.name}' creada.",
            metadata={"api_key_id": api_key.pk, "company_id": str(company.pk), "public_key": public_key},
        )

        data = ApiKeySerializer(api_key).data
        data["secret_key"] = raw_secret
        return Response(data, status=status.HTTP_201_CREATED)


class ApiKeyToggleView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, key_id):
        company, _, _ = _resolve_api_key_company(request)
        api_key = _get_company_api_key(company, key_id)

        if api_key.status == ApiKey.Status.REVOKED:
            return Response(
                {"detail": "Esta API Key fue revocada. Genera una nueva clave para volver a habilitarla."},
                status=status.HTTP_409_CONFLICT,
            )

        next_active = not api_key.is_active
        api_key.is_active = next_active
        api_key.status = ApiKey.Status.ACTIVE if next_active else ApiKey.Status.INACTIVE
        api_key.save(update_fields=["is_active", "status", "updated_at"])

        write_audit_log(
            request=request,
            actor=request.user,
            tenant=company.tenant,
            action="api_key_toggled",
            entity="ApiKey",
            entity_id=None,
            status=AuditLog.STATUS_SUCCESS,
            message=f"API Key '{api_key.name}' {'activada' if next_active else 'desactivada'}.",
            metadata={"api_key_id": api_key.pk, "is_active": next_active},
        )
        return Response(ApiKeySerializer(api_key).data)


class ApiKeyRevokeView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, key_id):
        company, _, _ = _resolve_api_key_company(request)
        api_key = _get_company_api_key(company, key_id)

        if api_key.status == ApiKey.Status.REVOKED:
            return Response(ApiKeySerializer(api_key).data)

        api_key.status = ApiKey.Status.REVOKED
        api_key.is_active = False
        api_key.revoked_at = timezone.now()
        api_key.save(update_fields=["status", "is_active", "revoked_at", "updated_at"])

        write_audit_log(
            request=request,
            actor=request.user,
            tenant=company.tenant,
            action="api_key_revoked",
            entity="ApiKey",
            entity_id=None,
            status=AuditLog.STATUS_WARNING,
            message=f"API Key '{api_key.name}' revocada.",
            metadata={"api_key_id": api_key.pk},
        )
        return Response(ApiKeySerializer(api_key).data)


class ApiKeyRegenerateView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, key_id):
        company, _, _ = _resolve_api_key_company(request)
        api_key = _get_company_api_key(company, key_id)

        raw_secret, prefix, last4, hashed = ApiKey.generate_secret_bundle()
        now = timezone.now()

        with transaction.atomic():
            api_key.key_prefix = prefix
            api_key.secret_last4 = last4
            api_key.hashed_key = hashed
            api_key.status = ApiKey.Status.ACTIVE
            api_key.is_active = True
            api_key.revoked_at = None
            api_key.regenerated_at = now
            api_key.save(
                update_fields=[
                    "key_prefix",
                    "secret_last4",
                    "hashed_key",
                    "status",
                    "is_active",
                    "revoked_at",
                    "regenerated_at",
                    "updated_at",
                ]
            )

        write_audit_log(
            request=request,
            actor=request.user,
            tenant=company.tenant,
            action="api_key_regenerated",
            entity="ApiKey",
            entity_id=None,
            status=AuditLog.STATUS_SUCCESS,
            message=f"Nueva clave secreta generada para '{api_key.name}'.",
            metadata={"api_key_id": api_key.pk, "public_key": api_key.public_key},
        )

        data = ApiKeySerializer(api_key).data
        data["secret_key"] = raw_secret
        return Response(data)


class ApiKeyDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, key_id):
        company, _, _ = _resolve_api_key_company(request)
        api_key = _get_company_api_key(company, key_id)
        name = api_key.name
        pk = api_key.pk
        api_key.delete()

        write_audit_log(
            request=request,
            actor=request.user,
            tenant=company.tenant,
            action="api_key_deleted",
            entity="ApiKey",
            entity_id=None,
            status=AuditLog.STATUS_WARNING,
            message=f"API Key '{name}' eliminada.",
            metadata={"api_key_id": pk},
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


def _get_company_webhook(company, webhook_id) -> WebhookEndpoint:
    return get_object_or_404(
        WebhookEndpoint.objects.select_related("created_by"),
        pk=webhook_id,
        tenant_id=company.tenant_id,
        company=company,
    )


class WebhookEndpointListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = _resolve_api_key_company(request)
        endpoints = WebhookEndpoint.objects.select_related("created_by").filter(
            tenant_id=company.tenant_id,
            company=company,
        )
        return Response(
            {
                "results": WebhookEndpointSerializer(endpoints, many=True).data,
                "event_catalog": WEBHOOK_EVENT_CATALOG,
            }
        )

    def post(self, request):
        company, _, _ = _resolve_api_key_company(request)
        serializer = WebhookEndpointCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        name = serializer.validated_data["name"]
        url = serializer.validated_data["url"]
        events = serializer.validated_data["events"]

        if WebhookEndpoint.objects.filter(
            tenant_id=company.tenant_id,
            company=company,
            name__iexact=name,
        ).exists():
            return Response(
                {"detail": "Ya existe un Webhook con ese nombre en esta empresa.", "name": ["Ya existe un Webhook con ese nombre."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_secret, prefix, last4, encrypted = WebhookEndpoint.generate_signing_secret()
        with transaction.atomic():
            endpoint = WebhookEndpoint.objects.create(
                tenant_id=company.tenant_id,
                company=company,
                created_by=request.user,
                name=name,
                url=url,
                events=events,
                secret_prefix=prefix,
                secret_last4=last4,
                encrypted_signing_secret=encrypted,
                status=WebhookEndpoint.Status.ACTIVE,
                is_active=True,
            )

        write_audit_log(
            request=request,
            actor=request.user,
            tenant=company.tenant,
            action="webhook_endpoint_created",
            entity="WebhookEndpoint",
            entity_id=None,
            status=AuditLog.STATUS_SUCCESS,
            message=f"Webhook '{endpoint.name}' creado.",
            metadata={"webhook_id": endpoint.pk, "url": endpoint.url, "events": events},
        )
        data = WebhookEndpointSerializer(endpoint).data
        data["signing_secret"] = raw_secret
        return Response(data, status=status.HTTP_201_CREATED)


class WebhookEndpointToggleView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, webhook_id):
        company, _, _ = _resolve_api_key_company(request)
        endpoint = _get_company_webhook(company, webhook_id)

        if endpoint.status == WebhookEndpoint.Status.REVOKED:
            return Response(
                {"detail": "Este Webhook fue revocado. Genera un nuevo secreto para volver a habilitarlo."},
                status=status.HTTP_409_CONFLICT,
            )

        next_active = not endpoint.is_active
        endpoint.is_active = next_active
        endpoint.status = WebhookEndpoint.Status.ACTIVE if next_active else WebhookEndpoint.Status.INACTIVE
        endpoint.save(update_fields=["is_active", "status", "updated_at"])

        write_audit_log(
            request=request,
            actor=request.user,
            tenant=company.tenant,
            action="webhook_endpoint_toggled",
            entity="WebhookEndpoint",
            entity_id=None,
            status=AuditLog.STATUS_SUCCESS,
            message=f"Webhook '{endpoint.name}' {'activado' if next_active else 'desactivado'}.",
            metadata={"webhook_id": endpoint.pk, "is_active": next_active},
        )
        return Response(WebhookEndpointSerializer(endpoint).data)


class WebhookEndpointRevokeView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, webhook_id):
        company, _, _ = _resolve_api_key_company(request)
        endpoint = _get_company_webhook(company, webhook_id)
        if endpoint.status == WebhookEndpoint.Status.REVOKED:
            return Response(WebhookEndpointSerializer(endpoint).data)

        endpoint.status = WebhookEndpoint.Status.REVOKED
        endpoint.is_active = False
        endpoint.revoked_at = timezone.now()
        endpoint.save(update_fields=["status", "is_active", "revoked_at", "updated_at"])

        write_audit_log(
            request=request,
            actor=request.user,
            tenant=company.tenant,
            action="webhook_endpoint_revoked",
            entity="WebhookEndpoint",
            entity_id=None,
            status=AuditLog.STATUS_WARNING,
            message=f"Webhook '{endpoint.name}' revocado.",
            metadata={"webhook_id": endpoint.pk},
        )
        return Response(WebhookEndpointSerializer(endpoint).data)


class WebhookEndpointRegenerateView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, webhook_id):
        company, _, _ = _resolve_api_key_company(request)
        endpoint = _get_company_webhook(company, webhook_id)
        raw_secret, prefix, last4, encrypted = WebhookEndpoint.generate_signing_secret()
        now = timezone.now()

        with transaction.atomic():
            endpoint.secret_prefix = prefix
            endpoint.secret_last4 = last4
            endpoint.encrypted_signing_secret = encrypted
            endpoint.status = WebhookEndpoint.Status.ACTIVE
            endpoint.is_active = True
            endpoint.revoked_at = None
            endpoint.regenerated_at = now
            endpoint.save(
                update_fields=[
                    "secret_prefix",
                    "secret_last4",
                    "encrypted_signing_secret",
                    "status",
                    "is_active",
                    "revoked_at",
                    "regenerated_at",
                    "updated_at",
                ]
            )

        write_audit_log(
            request=request,
            actor=request.user,
            tenant=company.tenant,
            action="webhook_endpoint_regenerated",
            entity="WebhookEndpoint",
            entity_id=None,
            status=AuditLog.STATUS_SUCCESS,
            message=f"Nuevo signing secret generado para Webhook '{endpoint.name}'.",
            metadata={"webhook_id": endpoint.pk},
        )
        data = WebhookEndpointSerializer(endpoint).data
        data["signing_secret"] = raw_secret
        return Response(data)


class WebhookEndpointTestView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, webhook_id):
        company, _, _ = _resolve_api_key_company(request)
        endpoint = _get_company_webhook(company, webhook_id)
        if endpoint.status == WebhookEndpoint.Status.REVOKED:
            return Response(
                {"detail": "No se puede probar un Webhook revocado. Restablece su secreto primero."},
                status=status.HTTP_409_CONFLICT,
            )
        delivery = deliver_to_endpoint(
            endpoint,
            event_type="webhook.test",
            data={
                "message": "Prueba de conexión en tiempo real desde NUVVI.",
                "company_name": company.legal_name,
                "environment": company.environment,
            },
        )
        return Response(
            {
                "endpoint": WebhookEndpointSerializer(endpoint).data,
                "delivery": WebhookDeliverySerializer(delivery).data,
            }
        )


class WebhookEndpointDeliveriesView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, webhook_id):
        company, _, _ = _resolve_api_key_company(request)
        endpoint = _get_company_webhook(company, webhook_id)
        deliveries = endpoint.deliveries.all()[:25]
        return Response({"results": WebhookDeliverySerializer(deliveries, many=True).data})


class WebhookEndpointDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, webhook_id):
        company, _, _ = _resolve_api_key_company(request)
        endpoint = _get_company_webhook(company, webhook_id)
        name = endpoint.name
        pk = endpoint.pk
        endpoint.delete()

        write_audit_log(
            request=request,
            actor=request.user,
            tenant=company.tenant,
            action="webhook_endpoint_deleted",
            entity="WebhookEndpoint",
            entity_id=None,
            status=AuditLog.STATUS_WARNING,
            message=f"Webhook '{name}' eliminado.",
            metadata={"webhook_id": pk},
        )
        return Response(status=status.HTTP_204_NO_CONTENT)
