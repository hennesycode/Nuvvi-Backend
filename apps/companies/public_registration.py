import logging
import re

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone
from django.utils.html import escape
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.audit.models import AuditLog
from apps.audit.services import write_audit_log
from apps.dian.models import MatiasConnection

from .models import Company, CompanySyncAttempt
from .serializers import fetch_catalogs
from .services import (
    CompanyApplicationService,
    CompanyValidationError,
    has_valid_email_domain,
    normalize_email,
    normalize_nit,
)

logger = logging.getLogger(__name__)

CATALOG_ENDPOINTS = (
    ("countries", "/countries"),
    ("departments", "/departments"),
    ("cities", "/cities"),
    ("identity_documents", "/identity-documents"),
    ("organization_types", "/organization-type"),
    ("accounting_regimes", "/accounting-regime"),
    ("fiscal_regimes", "/fiscal-regime"),
)


class PublicRegistrationReadThrottle(AnonRateThrottle):
    rate = "180/hour"


class PublicRegistrationCreateThrottle(AnonRateThrottle):
    rate = "20/hour"


def resolve_public_registration_environment() -> str:
    configured = str(getattr(settings, "PUBLIC_CLIENT_REGISTRATION_ENVIRONMENT", "") or "").strip().lower()
    valid = dict(MatiasConnection.ENVIRONMENT_CHOICES)
    if configured in valid:
        return configured
    return MatiasConnection.ENVIRONMENT_SANDBOX


def get_public_catalogs(environment: str) -> dict[str, list]:
    """Return cached MATIAS catalogs without exposing secrets or hammering the provider."""
    connection = MatiasConnection.objects.filter(environment=environment).first()
    fallback_env = (
        MatiasConnection.ENVIRONMENT_PRODUCTION
        if environment == MatiasConnection.ENVIRONMENT_SANDBOX
        else MatiasConnection.ENVIRONMENT_SANDBOX
    )
    fallback_conn = MatiasConnection.objects.filter(environment=fallback_env).first()

    catalogs: dict[str, list] = {}
    missing_from_cache = False
    for key, endpoint in CATALOG_ENDPOINTS:
        sync = connection.catalog_syncs.filter(endpoint=endpoint).first() if connection else None
        if sync and sync.catalog_data:
            catalogs[key] = sync.catalog_data
            continue
        fallback_sync = fallback_conn.catalog_syncs.filter(endpoint=endpoint).first() if fallback_conn else None
        if fallback_sync and fallback_sync.catalog_data:
            catalogs[key] = fallback_sync.catalog_data
            continue
        catalogs[key] = []
        missing_from_cache = True

    # Only fall back to live fetch if the connection is configured and enabled and cache is empty.
    if missing_from_cache and connection and connection.enabled and connection.base_url:
        try:
            fetched = fetch_catalogs(environment)
            for key, _endpoint in CATALOG_ENDPOINTS:
                if not catalogs.get(key) and fetched.get(key):
                    catalogs[key] = fetched[key]
        except Exception:
            logger.warning("No fue posible consultar catálogos en vivo para registro público.", exc_info=True)
    return catalogs


class PublicCompanyRegistrationSerializer(serializers.Serializer):
    request_id = serializers.CharField(max_length=80)
    company_name = serializers.CharField(max_length=100)
    trade_name = serializers.CharField(max_length=250, required=False, allow_blank=True, default="")
    nit = serializers.CharField(max_length=20)
    identity_document_id = serializers.CharField(max_length=50)
    identity_document_code = serializers.CharField(max_length=20, required=False, allow_blank=True, default="")
    identity_document_name = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    verification_digit = serializers.CharField(max_length=2, required=False, allow_blank=True, default="")
    organization_type_id = serializers.CharField(max_length=50)
    organization_type_code = serializers.CharField(max_length=20, required=False, allow_blank=True, default="")
    organization_type_name = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    accounting_regime_id = serializers.CharField(max_length=50)
    accounting_regime_code = serializers.CharField(max_length=20, required=False, allow_blank=True, default="")
    accounting_regime_name = serializers.CharField(max_length=160, required=False, allow_blank=True, default="")
    fiscal_regime_id = serializers.CharField(max_length=50)
    fiscal_regime_code = serializers.CharField(max_length=20, required=False, allow_blank=True, default="")
    fiscal_regime_name = serializers.CharField(max_length=160, required=False, allow_blank=True, default="")
    email = serializers.EmailField(max_length=255)
    first_name = serializers.CharField(max_length=100)
    last_name = serializers.CharField(max_length=100)
    country_id = serializers.CharField(max_length=50)
    department_id = serializers.CharField(max_length=50, required=False, allow_blank=True, default="")
    city_id = serializers.CharField(max_length=50)
    address = serializers.CharField(max_length=255)
    mobile = serializers.CharField(max_length=50)
    phone = serializers.CharField(max_length=50, required=False, allow_blank=True, default="")
    password = serializers.CharField(min_length=8, write_only=True, trim_whitespace=False)
    password_confirmation = serializers.CharField(write_only=True, trim_whitespace=False)
    accepted_terms = serializers.BooleanField()
    website = serializers.CharField(required=False, allow_blank=True, default="", write_only=True)

    def validate_accepted_terms(self, value):
        if not value:
            raise serializers.ValidationError("Debes confirmar que los datos son verídicos y aceptar los términos.")
        return value

    def validate_website(self, value):
        if str(value or "").strip():
            raise serializers.ValidationError("Solicitud inválida.")
        return ""

    def validate_request_id(self, value):
        cleaned = str(value or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", cleaned):
            raise serializers.ValidationError("El identificador de solicitud no es válido.")
        return cleaned

    def validate(self, attrs):
        environment = resolve_public_registration_environment()
        attrs["environment"] = environment
        attrs["company_name"] = str(attrs["company_name"]).strip().upper()
        attrs["trade_name"] = str(attrs.get("trade_name") or "").strip()
        attrs["first_name"] = str(attrs["first_name"]).strip().upper()
        attrs["last_name"] = str(attrs["last_name"]).strip().upper()
        attrs["address"] = str(attrs["address"]).strip()
        attrs["nit"] = normalize_nit(attrs["nit"])
        attrs["email"] = normalize_email(attrs["email"])

        if len(attrs["company_name"]) < 3:
            raise serializers.ValidationError({"company_name": "Ingresa al menos 3 caracteres para la razón social o nombre."})
        if len(attrs["first_name"]) < 2 or len(attrs["last_name"]) < 2:
            raise serializers.ValidationError({"first_name": "Ingresa nombres y apellidos del titular."})
        if len(attrs["address"]) < 5:
            raise serializers.ValidationError({"address": "Ingresa una dirección de al menos 5 caracteres."})
        if not attrs["nit"] or not attrs["nit"].isdigit() or not (5 <= len(attrs["nit"]) <= 15):
            raise serializers.ValidationError({"nit": "El número de documento debe contener entre 5 y 15 dígitos."})

        for field in (
            "identity_document_id",
            "organization_type_id",
            "accounting_regime_id",
            "fiscal_regime_id",
            "country_id",
            "city_id",
        ):
            if not str(attrs[field]).isdigit():
                raise serializers.ValidationError({field: "El identificador del catálogo debe ser numérico."})

        # Idempotent retry check for same request_id + nit + email
        prior_attempt = CompanySyncAttempt.objects.filter(
            request_identifier=attrs["request_id"],
            operation="CREATE",
            company__isnull=False,
        ).select_related("company", "company__owner_user").first()
        retry_company = prior_attempt.company if prior_attempt else None
        retrying_same_company = bool(
            retry_company
            and retry_company.environment == environment
            and retry_company.nit == attrs["nit"]
            and retry_company.email.lower() == attrs["email"]
        )
        if prior_attempt and not retrying_same_company:
            raise serializers.ValidationError({"request_id": "El identificador de solicitud ya fue utilizado."})

        if not retrying_same_company:
            if Company.objects.filter(
                environment=environment,
                nit=attrs["nit"],
                is_platform_issuer=True,
                archived_at__isnull=True,
            ).exists():
                raise serializers.ValidationError({"nit": "Este número de documento no está disponible para registro público."})
            if Company.objects.filter(environment=environment, nit=attrs["nit"]).exists():
                raise serializers.ValidationError({"nit": "Ya existe una cuenta registrada con este número de documento."})
            if Company.objects.filter(environment=environment, email__iexact=attrs["email"]).exists():
                raise serializers.ValidationError({"email": "Ya existe una cuenta registrada con este correo electrónico."})
            if User.objects.filter(email__iexact=attrs["email"]).exists():
                raise serializers.ValidationError({"email": "Ya existe un usuario registrado con este correo electrónico."})

        if not has_valid_email_domain(attrs["email"]):
            raise serializers.ValidationError({"email": "El dominio del correo electrónico no es válido o no existe en DNS."})

        if attrs.get("verification_digit") and not str(attrs["verification_digit"]).isdigit():
            raise serializers.ValidationError({"verification_digit": "El dígito de verificación debe ser numérico."})

        mobile = str(attrs.get("mobile") or "").strip()
        if not re.fullmatch(r"\+57\d{10}", mobile):
            raise serializers.ValidationError({"mobile": "El celular debe usar +57 seguido de 10 dígitos."})
        phone = str(attrs.get("phone") or "").strip()
        if phone and not re.fullmatch(r"\+57\d{10}", phone):
            raise serializers.ValidationError({"phone": "El teléfono fijo debe usar +57 seguido de 10 dígitos."})

        if attrs["password"] != attrs["password_confirmation"]:
            raise serializers.ValidationError({"password_confirmation": "Las contraseñas no coinciden."})

        # Validate catalog IDs when cached catalogs exist
        catalogs = get_public_catalogs(environment)
        for field, cat_key, label in (
            ("country_id", "countries", "El país"),
            ("city_id", "cities", "La ciudad"),
            ("identity_document_id", "identity_documents", "El tipo de identificación"),
            ("organization_type_id", "organization_types", "El tipo de contribuyente"),
            ("accounting_regime_id", "accounting_regimes", "El régimen contable"),
            ("fiscal_regime_id", "fiscal_regimes", "La responsabilidad fiscal"),
        ):
            items = catalogs.get(cat_key) or []
            if not items:
                continue
            valid_ids = {
                str(item.get("id") or item.get("value") or item.get("code") or item.get("uuid") or "")
                for item in items
            }
            if str(attrs[field]) not in valid_ids:
                raise serializers.ValidationError({field: f"{label} seleccionado no existe en el catálogo."})

        if attrs.get("department_id") and catalogs.get("departments"):
            dept_ids = {
                str(item.get("id") or item.get("value") or item.get("code") or item.get("uuid") or "")
                for item in catalogs["departments"]
            }
            if str(attrs["department_id"]) not in dept_ids:
                raise serializers.ValidationError({"department_id": "El departamento seleccionado no existe en el catálogo."})

        if catalogs.get("cities") and attrs.get("department_id"):
            selected_city = next(
                (
                    item
                    for item in catalogs["cities"]
                    if str(item.get("id") or item.get("value") or item.get("code") or item.get("uuid") or "")
                    == str(attrs["city_id"])
                ),
                None,
            )
            department_value = (selected_city or {}).get("department")
            if isinstance(department_value, dict):
                department_value = department_value.get("id") or department_value.get("code")
            city_department = str(
                (selected_city or {}).get("department_id")
                or department_value
                or (selected_city or {}).get("departmentId")
                or ""
            )
            if city_department and city_department != str(attrs["department_id"]):
                raise serializers.ValidationError({"city_id": "La ciudad no corresponde al departamento seleccionado."})

        attrs["_retry_company"] = retry_company if retrying_same_company else None
        return attrs


def send_public_registration_welcome_email(company: Company, owner_user: User) -> bool:
    """Send branded welcome email with login details (never includes plaintext password)."""
    base_url = str(settings.FRONTEND_BASE_URL or "https://nuvvi.cloud").rstrip("/")
    login_url = f"{base_url}/login"
    doc_display = f"{company.nit}-{company.verification_digit}" if company.verification_digit else company.nit
    doc_type = company.identity_document_name or company.identity_document_code or "Documento"
    created_label = timezone.localtime(company.created_at).strftime("%d/%m/%Y %I:%M %p")
    full_name = owner_user.full_name or f"{company.owner_first_name} {company.owner_last_name}".strip()
    username = owner_user.username or owner_user.email

    subject = "¡Tu cuenta en Nuvvi ha sido creada exitosamente!"
    text_message = (
        f"Hola {full_name},\n\n"
        f"¡Listo! Tu cuenta en Nuvvi ha sido creada exitosamente.\n"
        f"Un administrador del sistema se encargará de revisarla y completar la habilitación de tu operación.\n\n"
        f"DATOS DE TU CUENTA\n"
        f"- Razón social / Nombre: {company.legal_name}\n"
        f"- {doc_type}: {doc_display}\n"
        f"- Fecha de registro: {created_label}\n"
        f"- Estado: Pendiente de revisión administrativa\n\n"
        f"DATOS DE ACCESO\n"
        f"- Correo de acceso: {owner_user.email}\n"
        f"- Usuario: {username}\n"
        f"- Contraseña: La contraseña que definiste durante tu registro (por seguridad no la enviamos por correo).\n"
        f"- Iniciar sesión: {login_url}\n\n"
        f"Gracias por elegir Nuvvi.\n"
    )
    html_message = f"""
    <div style="margin:0;padding:0;background:#F4F9FF;font-family:Arial,Helvetica,sans-serif;color:#102F4B;">
      <div style="max-width:650px;margin:0 auto;padding:32px 16px;">
        <div style="background:#ffffff;border:1px solid #D9ECFA;border-radius:28px;overflow:hidden;box-shadow:0 20px 50px rgba(36,111,193,.15);">
          <div style="background:linear-gradient(135deg,#0C1E33,#1D5FA8,#246FC1);padding:34px 30px;text-align:center;color:#fff;">
            <img src="{base_url}/logo-favicon-nuvvi.png" alt="Nuvvi" style="width:68px;height:68px;object-fit:contain;margin-bottom:14px;" />
            <div style="display:inline-block;background:rgba(23,140,104,.28);border:1px solid rgba(167,230,209,.55);color:#D8F5EB;font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;padding:6px 14px;border-radius:999px;margin-bottom:12px;">✓ Cuenta creada exitosamente</div>
            <h1 style="margin:0;font-size:26px;letter-spacing:-.01em;">¡Bienvenido a Nuvvi!</h1>
            <p style="margin:8px 0 0;color:#D9ECFA;font-size:14px;">{escape(company.legal_name)}</p>
          </div>

          <div style="padding:30px;">
            <p style="font-size:16px;margin:0 0 10px;">Hola <strong>{escape(full_name)}</strong>,</p>
            <p style="font-size:14px;line-height:1.65;color:#39566F;margin:0 0 22px;">
              Tu cuenta en Nuvvi ha sido creada exitosamente. Un administrador del sistema revisará tu información para completar la habilitación de tu empresa y acompañarte en el arranque.
            </p>

            <div style="background:#EDF8FF;border:1px solid #BFDDFB;border-radius:18px;padding:20px;margin:0 0 18px;">
              <p style="margin:0 0 12px;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.08em;color:#246FC1;">Tus datos de acceso</p>
              <table style="width:100%;border-collapse:collapse;font-size:14px;color:#102F4B;">
                <tr>
                  <td style="padding:6px 0;border-bottom:1px solid #D9ECFA;color:#39566F;">Correo de acceso</td>
                  <td style="padding:6px 0;border-bottom:1px solid #D9ECFA;text-align:right;font-weight:700;">{escape(owner_user.email)}</td>
                </tr>
                <tr>
                  <td style="padding:6px 0;border-bottom:1px solid #D9ECFA;color:#39566F;">Usuario</td>
                  <td style="padding:6px 0;border-bottom:1px solid #D9ECFA;text-align:right;font-weight:700;font-family:monospace;">{escape(username)}</td>
                </tr>
                <tr>
                  <td style="padding:8px 0 0;color:#39566F;">Contraseña</td>
                  <td style="padding:8px 0 0;text-align:right;font-size:12px;color:#526579;">La que definiste en tu registro</td>
                </tr>
              </table>
              <p style="margin:12px 0 0;font-size:12px;line-height:1.5;color:#526579;">
                Por tu seguridad, no enviamos contraseñas en texto plano por correo. Usa el correo o usuario anterior junto con la contraseña que elegiste al registrarte.
              </p>
            </div>

            <div style="background:#F8FCFF;border:1px solid #D9ECFA;border-radius:18px;padding:20px;margin:0 0 18px;">
              <p style="margin:0 0 12px;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.08em;color:#246FC1;">Resumen del registro</p>
              <table style="width:100%;border-collapse:collapse;font-size:13px;color:#39566F;">
                <tr>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;">Empresa / Titular</td>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;text-align:right;font-weight:700;color:#102F4B;">{escape(company.legal_name)}</td>
                </tr>
                <tr>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;">{escape(doc_type)}</td>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;text-align:right;font-weight:700;color:#102F4B;">{escape(doc_display)}</td>
                </tr>
                <tr>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;">Fecha de registro</td>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;text-align:right;color:#102F4B;">{created_label}</td>
                </tr>
                <tr>
                  <td style="padding:8px 0 0;font-weight:700;color:#102F4B;">Estado</td>
                  <td style="padding:8px 0 0;text-align:right;font-weight:700;color:#178C68;">Creada · En revisión administrativa</td>
                </tr>
              </table>
            </div>

            <div style="text-align:center;margin:26px 0;">
              <a href="{login_url}" style="display:inline-block;background:#246FC1;color:#fff;text-decoration:none;font-weight:700;font-size:15px;padding:14px 32px;border-radius:14px;box-shadow:0 10px 26px rgba(36,111,193,.28);">Iniciar sesión en Nuvvi</a>
            </div>

            <div style="background:#EBFBF5;border:1px solid #A7E6D1;border-radius:14px;padding:14px 16px;margin:0 0 18px;">
              <p style="margin:0;font-size:13px;color:#145943;"><strong>¿Qué sigue?</strong> Un administrador de Nuvvi revisará tu cuenta, asignará tu plan y habilitará la conexión correspondiente.</p>
            </div>

            <p style="font-size:11px;line-height:1.55;color:#6C8398;margin:0;">
              Si no realizaste este registro, ignora este mensaje o contáctanos de inmediato.
            </p>
          </div>
        </div>
      </div>
    </div>
    """
    try:
        send_mail(
            subject,
            text_message,
            settings.DEFAULT_FROM_EMAIL,
            [owner_user.email],
            html_message=html_message,
            fail_silently=False,
        )
        return True
    except Exception:
        logger.warning("No fue posible enviar el correo de bienvenida para %s.", owner_user.email, exc_info=True)
        return False


def _registration_response_payload(company: Company, *, email_sent: bool) -> dict:
    base_url = str(settings.FRONTEND_BASE_URL or "https://nuvvi.cloud").rstrip("/")
    owner = company.owner_user
    return {
        "id": str(company.id),
        "legal_name": company.legal_name,
        "trade_name": company.trade_name,
        "nit": company.nit,
        "verification_digit": company.verification_digit,
        "identity_document_name": company.identity_document_name,
        "email": company.email,
        "username": owner.username if owner else company.email,
        "owner_full_name": owner.full_name if owner else f"{company.owner_first_name} {company.owner_last_name}".strip(),
        "status_label": "Cuenta creada · Pendiente de revisión",
        "email_sent": email_sent,
        "login_url": f"{base_url}/login",
        "created_at": company.created_at.isoformat(),
    }


class PublicClientCatalogsView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [PublicRegistrationReadThrottle]

    @extend_schema(responses={200: {"type": "object", "additionalProperties": {"type": "array", "items": {}}}})
    def get(self, request):
        environment = resolve_public_registration_environment()
        return Response(get_public_catalogs(environment))


class PublicClientIdentityCheckView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [PublicRegistrationReadThrottle]

    @extend_schema(responses={200: {}})
    def get(self, request):
        environment = resolve_public_registration_environment()
        nit = normalize_nit(request.query_params.get("nit"))
        email = normalize_email(request.query_params.get("email"))
        retry_id = str(request.query_params.get("request_id") or "").strip()

        retry_company = None
        if retry_id and re.fullmatch(r"[A-Za-z0-9_-]{8,80}", retry_id):
            attempt = (
                CompanySyncAttempt.objects.filter(
                    request_identifier=retry_id,
                    operation="CREATE",
                    company__isnull=False,
                )
                .select_related("company")
                .first()
            )
            if (
                attempt
                and attempt.company.environment == environment
                and attempt.company.nit == nit
                and attempt.company.email.lower() == email
            ):
                retry_company = attempt.company

        nit_qs = Company.objects.filter(environment=environment, nit=nit) if nit else Company.objects.none()
        email_qs = Company.objects.filter(environment=environment, email__iexact=email) if email else Company.objects.none()
        user_qs = User.objects.filter(email__iexact=email) if email else User.objects.none()
        if retry_company:
            nit_qs = nit_qs.exclude(pk=retry_company.pk)
            email_qs = email_qs.exclude(pk=retry_company.pk)
            if retry_company.owner_user_id:
                user_qs = user_qs.exclude(pk=retry_company.owner_user_id)

        return Response(
            {
                "nit_exists": bool(nit and nit_qs.exists()),
                "email_exists": bool(email and (email_qs.exists() or user_qs.exists())),
                "email_domain_valid": has_valid_email_domain(email) if email else True,
            }
        )


class PublicClientRegisterView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [PublicRegistrationCreateThrottle]

    @extend_schema(request=PublicCompanyRegistrationSerializer, responses={201: {}})
    def post(self, request):
        serializer = PublicCompanyRegistrationSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = dict(serializer.validated_data)
        retry_company = data.pop("_retry_company", None)
        data.pop("website", None)
        data.pop("accepted_terms", None)
        # Never allow public callers to attach to an existing tenant or force restore.
        data["tenant_id"] = None
        data["confirm_restore"] = False
        environment = data["environment"]
        request_id = data["request_id"]

        if retry_company is not None:
            return Response(
                _registration_response_payload(retry_company, email_sent=False),
                status=status.HTTP_200_OK,
            )

        try:
            service = CompanyApplicationService(user=None, request=request, environment=environment)
            with transaction.atomic():
                company, _link, reused = service.create_local_company(data=data, request_id=request_id)
                if not reused:
                    company.notes = "Registro público autónomo completado por el cliente. Pendiente de revisión administrativa y sincronización."
                    company.save(update_fields=["notes", "updated_at"])
                    CompanySyncAttempt.objects.update_or_create(
                        request_identifier=request_id,
                        defaults={
                            "company": company,
                            "operation": "CREATE",
                            "http_method": "POST",
                            "endpoint": "/api/public/client-registration/",
                            "http_status": status.HTTP_201_CREATED,
                            "successful": True,
                            "error_code": "",
                            "error_message": "Registro público creado localmente; pendiente de revisión administrativa.",
                            "created_by": None,
                        },
                    )
                    write_audit_log(
                        request=request,
                        action="registro_publico_cliente",
                        entity="Company",
                        entity_id=company.id,
                        status=AuditLog.STATUS_SUCCESS,
                        message="Cliente registrado desde enlace público; pendiente de revisión administrativa.",
                        metadata={"environment": environment, "nit": company.nit, "email": company.email},
                    )
        except CompanyValidationError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        email_sent = False
        if not reused and company.owner_user:
            email_sent = send_public_registration_welcome_email(company, company.owner_user)

        return Response(
            _registration_response_payload(company, email_sent=email_sent),
            status=status.HTTP_200_OK if reused else status.HTTP_201_CREATED,
        )
