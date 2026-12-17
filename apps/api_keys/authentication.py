from __future__ import annotations

from django.utils import timezone
from rest_framework import authentication, exceptions, permissions

from apps.companies.models import Company

from .models import ApiKey


class ApiKeyAuthentication(authentication.BaseAuthentication):
    """
    Autenticación para software externo mediante API Key Public + API Key Secret.
    Cabeceras soportadas:
      - X-API-Public-Key + X-API-Secret-Key
      - Authorization: ApiKey <public_key>:<secret_key>
    """

    def authenticate(self, request):
        public_key = (request.META.get("HTTP_X_API_PUBLIC_KEY") or "").strip()
        secret_key = (request.META.get("HTTP_X_API_SECRET_KEY") or "").strip()

        if not public_key and not secret_key:
            auth_header = (request.META.get("HTTP_AUTHORIZATION") or "").strip()
            if auth_header.startswith("ApiKey "):
                token = auth_header[7:].strip()
                if ":" in token:
                    public_key, secret_key = token.split(":", 1)
                    public_key = public_key.strip()
                    secret_key = secret_key.strip()

        if not public_key and not secret_key:
            return None

        if not public_key or not secret_key:
            raise exceptions.AuthenticationFailed("Debes enviar tanto X-API-Public-Key como X-API-Secret-Key.")

        api_key = (
            ApiKey.objects.select_related("company", "tenant", "created_by")
            .filter(public_key=public_key)
            .first()
        )
        if not api_key or not api_key.verify_secret(secret_key):
            raise exceptions.AuthenticationFailed("Credenciales API inválidas, desactivadas o revocadas.")

        company = api_key.company
        if not company or company.archived_at or company.local_status != Company.LOCAL_ACTIVE:
            raise exceptions.AuthenticationFailed("La empresa asociada a esta API Key no está activa.")

        ApiKey.objects.filter(pk=api_key.pk).update(last_used_at=timezone.now())
        request.api_key = api_key
        request.api_company = company
        request.api_tenant = api_key.tenant
        return (api_key.created_by, api_key)

    def authenticate_header(self, request):
        return "ApiKey"


class HasValidApiKey(permissions.BasePermission):
    message = "Se requiere una API Key válida y activa para acceder a este recurso."

    def has_permission(self, request, view):
        return bool(getattr(request, "api_key", None) and getattr(request, "api_company", None))
