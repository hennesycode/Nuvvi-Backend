import hashlib
import json
import secrets
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.mail import send_mail
from django.utils import timezone
from django.utils.html import escape
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken, BlacklistedToken

from .models import User
from .serializers import (
    AdminUserSerializer, ColombiaLocationsSerializer, DetailResponseSerializer,
    PasswordChangeSerializer, PasswordSetupInfoSerializer, PasswordSetupSerializer,
    PortalContextSerializer, ProfileUpdateSerializer, UserSerializer,
)
from apps.audit.models import AuditLog
from apps.audit.services import write_audit_log


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _load_colombia_locations():
    data_path = Path(__file__).resolve().parent / "data" / "colombia_locations.json"
    with data_path.open(encoding="utf-8-sig") as data_file:
        return json.load(data_file)


def _send_admin_invitation(user: User, token: str) -> None:
    setup_url = f"{settings.FRONTEND_BASE_URL.rstrip('/')}/crear-contrasena/{token}"
    role_label = user.get_admin_role_display() if user.admin_role else "Superadministrador"
    created_at = timezone.localtime(user.created_at).strftime("%d/%m/%Y %I:%M %p")
    subject = "Nueva cuenta administrativa en Nuvvi"
    text_message = (
        f"Hola {user.full_name},\n\n"
        f"Se creó tu cuenta administrativa en Nuvvi con rol {role_label}.\n"
        f"Crea tu contraseña desde este enlace seguro: {setup_url}\n"
    )
    html_message = f"""
    <div style="margin:0;padding:0;background:#F8FCFF;font-family:Arial,Helvetica,sans-serif;color:#102F4B;">
      <div style="max-width:640px;margin:0 auto;padding:32px 18px;">
        <div style="background:#ffffff;border:1px solid #D9ECFA;border-radius:28px;overflow:hidden;box-shadow:0 18px 50px rgba(79,159,240,.16);">
          <div style="background:linear-gradient(135deg,#0C1E33,#246FC1);padding:30px;text-align:center;color:#fff;">
            <img src="{settings.FRONTEND_BASE_URL.rstrip('/')}/logo-favicon-nuvvi.png" alt="Nuvvi" style="width:84px;height:84px;object-fit:contain;margin-bottom:12px;" />
            <h1 style="margin:0;font-size:26px;letter-spacing:.04em;">Bienvenido a Nuvvi</h1>
            <p style="margin:8px 0 0;color:#D9ECFA;font-size:14px;">Nueva cuenta administrativa creada</p>
          </div>
          <div style="padding:30px;">
            <p style="font-size:17px;margin:0 0 12px;">Hola <strong>{escape(user.full_name)}</strong>,</p>
            <p style="font-size:14px;line-height:1.7;color:#39566F;margin:0 0 22px;">Tu cuenta fue creada desde la sección administrativa de Nuvvi. Para proteger el acceso, debes crear tu contraseña usando el enlace seguro de un solo uso.</p>
            <div style="background:#F8FCFF;border:1px solid #D9ECFA;border-radius:18px;padding:18px;margin:0 0 24px;">
              <p style="margin:0 0 8px;font-size:13px;color:#6C8398;"><strong>Correo:</strong> {escape(user.email)}</p>
              <p style="margin:0 0 8px;font-size:13px;color:#6C8398;"><strong>Rol:</strong> {escape(role_label)}</p>
              <p style="margin:0;font-size:13px;color:#6C8398;"><strong>Fecha de creación:</strong> {created_at}</p>
            </div>
            <div style="text-align:center;margin:28px 0;">
              <a href="{setup_url}" style="display:inline-block;background:#4F9FF0;color:#fff;text-decoration:none;font-weight:700;padding:14px 24px;border-radius:14px;box-shadow:0 10px 26px rgba(79,159,240,.28);">Crear mi contraseña</a>
            </div>
            <p style="font-size:12px;line-height:1.6;color:#6C8398;margin:0;">Si no reconoces esta invitación, ignora este correo. Por seguridad, el enlace es único, largo y expira automáticamente.</p>
          </div>
        </div>
      </div>
    </div>
    """
    send_mail(subject, text_message, settings.DEFAULT_FROM_EMAIL, [user.email], html_message=html_message, fail_silently=False)


class IsSuperAdmin(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(user and user.is_authenticated and (user.is_superuser or user.admin_role == User.ROLE_SUPERADMIN))


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=UserSerializer)
    def get(self, request):
        data = UserSerializer(request.user).data
        auth = getattr(request, "auth", None)
        is_impersonating = bool(auth and getattr(auth, "get", None) and auth.get("impersonating"))
        if is_impersonating:
            data["must_change_password"] = False
            data["impersonation"] = {
                "active": True,
                "company_id": auth.get("impersonated_company_id") or "",
                "company_name": auth.get("impersonated_company_name") or "",
                "company_nit": auth.get("impersonated_company_nit") or "",
                "impersonated_by_id": auth.get("impersonated_by_id"),
                "impersonated_by_email": auth.get("impersonated_by_email") or "",
                "impersonated_by_name": auth.get("impersonated_by_name") or "",
            }
        else:
            data["impersonation"] = None
        return Response(data)


class ExitImpersonationView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=None, responses=DetailResponseSerializer)
    def post(self, request):
        auth = getattr(request, "auth", None)
        is_impersonating = bool(auth and getattr(auth, "get", None) and auth.get("impersonating"))
        if is_impersonating:
            admin_id = auth.get("impersonated_by_id")
            admin_user = User.objects.filter(pk=admin_id).first() if admin_id else None
            write_audit_log(
                request=request,
                actor=admin_user or request.user,
                action="impersonacion_cliente_finalizada",
                entity="companies.Company",
                entity_id=None,
                status=AuditLog.STATUS_SUCCESS,
                message=f"Superadministrador salió del modo vista del cliente ({auth.get('impersonated_company_name') or request.user.email}).",
                metadata={
                    "company_id": auth.get("impersonated_company_id") or "",
                    "company_name": auth.get("impersonated_company_name") or "",
                    "target_user_id": request.user.id,
                    "target_user_email": request.user.email,
                    "impersonated_by_id": admin_id,
                    "impersonated_by_email": auth.get("impersonated_by_email") or "",
                },
            )
        return Response({"detail": "Vista de cliente cerrada correctamente."})


class ProfileView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=ProfileUpdateSerializer, responses=UserSerializer)
    def put(self, request):
        serializer = ProfileUpdateSerializer(request.user, data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        write_audit_log(
            request=request,
            action="perfil_actualizado",
            entity="accounts.User",
            entity_id=user.id,
            status=AuditLog.STATUS_SUCCESS,
            message="Usuario actualizó su perfil personal.",
            metadata={"email": user.email, "username": user.username},
        )
        return Response(UserSerializer(user).data)

    @extend_schema(request=ProfileUpdateSerializer, responses=UserSerializer)
    def patch(self, request):
        serializer = ProfileUpdateSerializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        write_audit_log(
            request=request,
            action="perfil_actualizado",
            entity="accounts.User",
            entity_id=user.id,
            status=AuditLog.STATUS_SUCCESS,
            message="Usuario actualizó parcialmente su perfil personal.",
            metadata={"email": user.email, "username": user.username},
        )
        return Response(UserSerializer(user).data)


class PasswordChangeView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=PasswordChangeSerializer, responses=DetailResponseSerializer)
    def post(self, request):
        auth = getattr(request, "auth", None)
        if auth and getattr(auth, "get", None) and auth.get("impersonating"):
            return Response(
                {"detail": "No puedes cambiar la contraseña del cliente desde el modo vista de cliente."},
                status=status.HTTP_403_FORBIDDEN,
            )
        serializer = PasswordChangeSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        request.user.set_password(serializer.validated_data["password"])
        request.user.must_change_password = False
        request.user.save(update_fields=["password", "must_change_password", "updated_at"])

        for token in OutstandingToken.objects.filter(user=request.user):
            BlacklistedToken.objects.get_or_create(token=token)

        write_audit_log(
            request=request,
            action="contrasena_actualizada",
            entity="accounts.User",
            entity_id=request.user.id,
            status=AuditLog.STATUS_SUCCESS,
            message="Usuario cambió su contraseña y se invalidaron sus sesiones.",
        )

        return Response({"detail": "Contraseña actualizada correctamente. Inicia sesión nuevamente."})


class ColombiaLocationsView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=ColombiaLocationsSerializer)
    def get(self, request):
        return Response(_load_colombia_locations())


class AdminUserViewSet(viewsets.ModelViewSet):
    serializer_class = AdminUserSerializer
    permission_classes = [IsSuperAdmin]
    search_fields = ["email", "full_name", "identification_number", "admin_role"]
    ordering_fields = ["created_at", "last_login", "full_name", "email"]
    ordering = ["-created_at"]

    def get_queryset(self):
        return User.objects.filter(is_staff=True).order_by("-created_at")

    def perform_create(self, serializer):
        user = serializer.save()
        write_audit_log(
            request=self.request,
            action="usuario_creado",
            entity="accounts.User",
            entity_id=user.id,
            status=AuditLog.STATUS_SUCCESS,
            message="Usuario administrativo creado.",
            metadata={"email": user.email, "username": user.username, "role": user.admin_role},
        )
        self._issue_invitation(user)

    def perform_update(self, serializer):
        user = serializer.save()
        write_audit_log(
            request=self.request,
            action="usuario_actualizado",
            entity="accounts.User",
            entity_id=user.id,
            status=AuditLog.STATUS_SUCCESS,
            message="Usuario administrativo actualizado.",
            metadata={"email": user.email, "username": user.username, "role": user.admin_role},
        )

    def perform_destroy(self, instance):
        metadata = {"email": instance.email, "username": instance.username, "identification_number": instance.identification_number}
        entity_id = instance.id
        instance.delete()
        write_audit_log(
            request=self.request,
            action="usuario_eliminado",
            entity="accounts.User",
            entity_id=entity_id,
            status=AuditLog.STATUS_SUCCESS,
            message="Usuario administrativo eliminado.",
            metadata=metadata,
        )

    @extend_schema(request=None, responses=AdminUserSerializer)
    @action(detail=True, methods=["post"], url_path="resend-invitation")
    def resend_invitation(self, request, pk=None):
        user = self.get_object()
        self._issue_invitation(user)
        return Response(AdminUserSerializer(user).data)

    def _issue_invitation(self, user: User):
        token = secrets.token_urlsafe(48)
        user.password_setup_token_hash = _hash_token(token)
        user.password_setup_expires_at = timezone.now() + timedelta(days=7)
        user.password_setup_used_at = None
        user.invitation_sent_at = timezone.now()
        user.save(update_fields=["password_setup_token_hash", "password_setup_expires_at", "password_setup_used_at", "invitation_sent_at", "updated_at"])
        try:
            _send_admin_invitation(user, token)
            write_audit_log(
                request=self.request,
                action="correo_invitacion_enviado",
                entity="accounts.User",
                entity_id=user.id,
                status=AuditLog.STATUS_SUCCESS,
                message="Correo de invitación enviado correctamente.",
                metadata={"email": user.email, "username": user.username},
            )
        except Exception as exc:
            write_audit_log(
                request=self.request,
                action="correo_invitacion_fallido",
                entity="accounts.User",
                entity_id=user.id,
                status=AuditLog.STATUS_ERROR,
                message="No se pudo enviar el correo de invitación.",
                error_message=str(exc),
                metadata={"email": user.email, "username": user.username},
            )
            raise


class PasswordSetupView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get_user(self, token: str):
        token_hash = _hash_token(token)
        return User.objects.filter(
            password_setup_token_hash=token_hash,
            password_setup_used_at__isnull=True,
            password_setup_expires_at__gt=timezone.now(),
        ).first()

    @extend_schema(responses={200: PasswordSetupInfoSerializer, 404: DetailResponseSerializer})
    def get(self, request, token):
        user = self.get_user(token)
        if not user:
            return Response({"detail": "El enlace no es válido o expiró."}, status=status.HTTP_404_NOT_FOUND)
        return Response({"full_name": user.full_name, "email": user.email, "username": user.username or user.identification_number or user.email, "identification_type": (user.identification_type or "").upper(), "identification_number": user.identification_number or "", "is_company_account": not user.is_staff})

    @extend_schema(request=PasswordSetupSerializer, responses={200: DetailResponseSerializer, 404: DetailResponseSerializer})
    def post(self, request, token):
        user = self.get_user(token)
        if not user:
            return Response({"detail": "El enlace no es válido o expiró."}, status=status.HTTP_404_NOT_FOUND)

        serializer = PasswordSetupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user.set_password(serializer.validated_data["password"])
        user.password_setup_used_at = timezone.now()
        user.password_setup_token_hash = ""
        user.is_active = True
        user.save(update_fields=["password", "password_setup_used_at", "password_setup_token_hash", "is_active", "updated_at"])
        write_audit_log(
            request=request,
            actor=user,
            action="contrasena_invitacion_creada",
            entity="accounts.User",
            entity_id=user.id,
            status=AuditLog.STATUS_SUCCESS,
            message="Usuario creó contraseña desde enlace de invitación.",
        )
        return Response({"detail": "Contraseña creada correctamente."})


class PortalContextView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[OpenApiParameter("company_id", str, description="Identificador de una empresa autorizada.")],
        responses={200: PortalContextSerializer, 403: DetailResponseSerializer},
    )
    def get(self, request):
        from django.db.models import Q
        from apps.companies.models import Company
        from apps.subscriptions.models import Subscription
        from apps.tenants.models import TenantUser

        user = request.user
        auth = getattr(request, "auth", None)
        is_impersonating = bool(auth and getattr(auth, "get", None) and auth.get("impersonating"))
        if (
            user.must_change_password
            and not user.is_staff
            and not user.is_superuser
            and not is_impersonating
        ):
            return Response(
                {
                    "detail": "Debes actualizar tu contraseña temporal antes de acceder a tu cuenta.",
                    "code": "password_change_required",
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        companies_qs = (
            Company.objects.select_related("tenant")
            .filter(archived_at__isnull=True)
            .filter(
                Q(owner_user=user)
                | Q(tenant__users__user=user, tenant__users__is_active=True)
            )
            .distinct()
            .order_by("legal_name")
        )

        memberships = {
            m.tenant_id: m.get_role_display()
            for m in TenantUser.objects.filter(user=user, is_active=True)
        }

        companies = []
        for c in companies_qs:
            role_label = "Titular" if c.owner_user_id == user.id else memberships.get(c.tenant_id, "Usuario")
            companies.append({
                "id": str(c.id),
                "tenant_id": c.tenant_id,
                "legal_name": c.legal_name,
                "trade_name": c.trade_name,
                "nit": c.nit,
                "verification_digit": c.verification_digit,
                "email": c.email,
                "environment": c.environment,
                "local_status": c.local_status,
                "onboarding_status": c.onboarding_status,
                "onboarding_status_label": c.get_onboarding_status_display(),
                "role_label": role_label,
            })

        requested_company_id = request.query_params.get("company_id")
        if requested_company_id:
            active_company = next((c for c in companies if c["id"] == requested_company_id), None)
            if active_company is None:
                return Response(
                    {"detail": "No tienes autorización para acceder a esta empresa."},
                    status=status.HTTP_403_FORBIDDEN,
                )
        else:
            active_company = companies[0] if companies else None

        subscription_data = None
        if active_company and active_company["tenant_id"]:
            sub = (
                Subscription.objects.select_related("plan", "bundle")
                .prefetch_related("payments")
                .filter(tenant_id=active_company["tenant_id"])
                .exclude(status=Subscription.Status.ARCHIVED)
                .order_by("-created_at")
                .first()
            )
            if sub:
                from django.utils import timezone as dj_timezone
                from apps.subscriptions.matias_quota_service import (
                    fetch_client_matias_summary,
                    get_subscription_consumption_breakdown,
                    reconcile_tenant_module_balances,
                )

                is_nuvvipay_only = bool(
                    not sub.bundle_id and sub.plan_id and sub.plan.plan_type == "nuvvipay"
                )
                should_sync = (not is_nuvvipay_only) and str(request.query_params.get("sync_quota") or "").strip() in {"1", "true", "yes"}
                if should_sync or (
                    (not is_nuvvipay_only)
                    and sub.matias_sync_status == "synced"
                    and (
                        sub.matias_last_synced_at is None
                        or (dj_timezone.now() - sub.matias_last_synced_at).total_seconds() > 300
                    )
                ):
                    try:
                        fetch_client_matias_summary(sub)
                        sub.refresh_from_db()
                    except Exception:
                        pass

                committed = 0 if is_nuvvipay_only else reconcile_tenant_module_balances(sub)
                assigned = 0 if is_nuvvipay_only else int(sub.matias_assigned_documents or 0)
                consumed = 0 if is_nuvvipay_only else int(sub.matias_consumed_documents or 0)
                available = max(0, assigned - consumed - committed)
                percent = round((consumed / assigned) * 100, 1) if assigned > 0 else 0.0
                breakdown = None if is_nuvvipay_only else get_subscription_consumption_breakdown(sub)
                subscription_data = {
                    "id": sub.pk,
                    "status": sub.status,
                    "plan_name": (sub.plan_snapshot or {}).get("name") or sub.plan.name,
                    "plan_type": sub.plan.plan_type if sub.plan_id else "",
                    "is_nuvvipay_only": is_nuvvipay_only,
                    "billing_cycle": sub.billing_cycle,
                    "current_period_start": sub.current_period_start.isoformat(),
                    "current_period_end": sub.current_period_end.isoformat(),
                    "price_snapshot": str(sub.price_snapshot),
                    "auto_renew": sub.auto_renew,
                    "effective_permissions": sub.effective_permissions,
                    "effective_limits": sub.effective_limits,
                    "quota": {
                        "assigned_documents": assigned,
                        "consumed_documents": consumed,
                        "committed_documents": committed,
                        "available_documents": available,
                        "consumption_percent": percent,
                        "rollover_documents": int(sub.rollover_documents or 0),
                        "sync_status": sub.matias_sync_status,
                        "last_synced_at": sub.matias_last_synced_at.isoformat() if sub.matias_last_synced_at else None,
                        "breakdown": breakdown,
                    },
                    "payments": [
                        {
                            "id": p.pk,
                            "amount": str(p.amount),
                            "status": p.status,
                            "payment_kind": p.payment_kind,
                            "payment_method": p.payment_method,
                            "plan_name_snapshot": p.plan_name_snapshot,
                            "paid_at": p.paid_at.isoformat() if p.paid_at else None,
                            "created_at": p.created_at.isoformat(),
                        }
                        for p in sub.payments.all()[:10]
                    ],
                }

        return Response({
            "companies": companies,
            "active_company": active_company,
            "subscription": subscription_data,
        })
