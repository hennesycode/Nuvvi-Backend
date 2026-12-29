from django.db import models
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.dian.matias_service import get_connection, get_records, matias_request
from apps.dian.models import MatiasConnection
from apps.accounts.models import User

from .models import Company, CompanyProviderLink, CompanySyncAttempt
from .services import has_valid_email_domain, normalize_email, normalize_nit, remote_records


class CompanyProviderLinkSerializer(serializers.ModelSerializer):
    provider_status_label = serializers.CharField(source="get_provider_status_display", read_only=True)

    class Meta:
        model = CompanyProviderLink
        fields = ["id", "provider", "environment", "parent_company_uuid", "matias_company_id", "matias_client_uuid", "remote_name", "remote_nit", "remote_email", "provider_status", "provider_status_label", "enabled_in_provider", "last_sync_at", "last_success_at", "last_error_code", "last_error_message", "last_remote_snapshot"]


class CompanySyncAttemptSerializer(serializers.ModelSerializer):
    class Meta:
        model = CompanySyncAttempt
        fields = ["id", "operation", "request_identifier", "http_method", "endpoint", "http_status", "successful", "error_code", "error_message", "response_time_ms", "created_at"]


class CompanyAccessUserSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    email = serializers.EmailField()
    username = serializers.CharField(allow_blank=True)
    first_name = serializers.CharField(allow_blank=True)
    last_name = serializers.CharField(allow_blank=True)
    full_name = serializers.CharField(allow_blank=True)
    is_active = serializers.BooleanField()
    last_login = serializers.DateTimeField(allow_null=True)


class CompanySerializer(serializers.ModelSerializer):
    provider_link = serializers.SerializerMethodField()
    recent_attempts = serializers.SerializerMethodField()
    access_user = serializers.SerializerMethodField()
    local_status_label = serializers.CharField(source="get_local_status_display", read_only=True)
    onboarding_status_label = serializers.CharField(source="get_onboarding_status_display", read_only=True)

    class Meta:
        model = Company
        fields = ["id", "tenant", "environment", "legal_name", "trade_name", "nit", "email", "owner_first_name", "owner_last_name", "owner_user", "access_user", "identity_document_id", "identity_document_code", "identity_document_name", "verification_digit", "organization_type_id", "organization_type_code", "organization_type_name", "accounting_regime_id", "accounting_regime_code", "accounting_regime_name", "fiscal_regime_id", "fiscal_regime_code", "fiscal_regime_name", "country_id", "department_id", "city_id", "address", "mobile", "phone", "notes", "assigned_executive", "local_status", "local_status_label", "onboarding_status", "onboarding_status_label", "created_by", "created_at", "updated_at", "archived_at", "provider_link", "recent_attempts"]
        read_only_fields = ["id", "tenant", "created_by", "created_at", "updated_at", "archived_at", "provider_link", "recent_attempts", "access_user", "local_status_label", "onboarding_status_label"]

    @extend_schema_field(CompanyAccessUserSerializer(allow_null=True))
    def get_access_user(self, obj):
        user = obj.owner_user
        if not user:
            return None
        return {
            "id": user.pk,
            "email": user.email,
            "username": user.username or "",
            "first_name": user.first_name or "",
            "last_name": user.last_name or "",
            "full_name": user.full_name or "",
            "is_active": user.is_active,
            "last_login": user.last_login.isoformat() if user.last_login else None,
        }

    @extend_schema_field(CompanyProviderLinkSerializer(allow_null=True))
    def get_provider_link(self, obj):
        environment = self.context.get("environment") or MatiasConnection.ENVIRONMENT_SANDBOX
        link = obj.provider_links.filter(provider=CompanyProviderLink.PROVIDER_MATIAS, environment=environment).first()
        return CompanyProviderLinkSerializer(link).data if link else None

    @extend_schema_field(CompanySyncAttemptSerializer(many=True))
    def get_recent_attempts(self, obj):
        return CompanySyncAttemptSerializer(obj.sync_attempts.all()[:8], many=True).data


class CompanyCreateSerializer(serializers.Serializer):
    request_id = serializers.CharField(max_length=80)
    company_name = serializers.CharField(max_length=100)
    trade_name = serializers.CharField(max_length=250, required=False, allow_blank=True, default="")
    nit = serializers.CharField(max_length=15)
    identity_document_id = serializers.CharField(max_length=50)
    identity_document_code = serializers.CharField(max_length=20, required=False, allow_blank=True)
    identity_document_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    verification_digit = serializers.CharField(max_length=2, required=False, allow_blank=True)
    organization_type_id = serializers.CharField(max_length=50)
    organization_type_code = serializers.CharField(max_length=20, required=False, allow_blank=True)
    organization_type_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    accounting_regime_id = serializers.CharField(max_length=50)
    accounting_regime_code = serializers.CharField(max_length=20, required=False, allow_blank=True)
    accounting_regime_name = serializers.CharField(max_length=160, required=False, allow_blank=True)
    fiscal_regime_id = serializers.CharField(max_length=50)
    fiscal_regime_code = serializers.CharField(max_length=20, required=False, allow_blank=True)
    fiscal_regime_name = serializers.CharField(max_length=160, required=False, allow_blank=True)
    email = serializers.EmailField(max_length=255)
    first_name = serializers.CharField(max_length=100)
    last_name = serializers.CharField(max_length=100)
    country_id = serializers.CharField(max_length=50)
    department_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    city_id = serializers.CharField(max_length=50)
    address = serializers.CharField(max_length=255)
    mobile = serializers.CharField(max_length=50)
    phone = serializers.CharField(max_length=50, required=False, allow_blank=True, default="")
    password = serializers.CharField(min_length=8, write_only=True, trim_whitespace=False)
    password_confirmation = serializers.CharField(write_only=True, trim_whitespace=False)
    environment = serializers.ChoiceField(choices=MatiasConnection.ENVIRONMENT_CHOICES, default=MatiasConnection.ENVIRONMENT_SANDBOX)
    tenant_id = serializers.IntegerField(required=False, allow_null=True)
    confirm_restore = serializers.BooleanField(required=False, default=False)

    def validate_tenant_id(self, value):
        if value is None:
            return value
        from apps.tenants.models import Tenant
        if not Tenant.objects.filter(pk=value).exists():
            raise serializers.ValidationError("La cuenta comercial seleccionada no existe.")
        return value

    def validate(self, attrs):
        attrs["nit"] = normalize_nit(attrs["nit"])
        attrs["email"] = normalize_email(attrs["email"])
        if not attrs["nit"] or not attrs["nit"].isdigit():
            raise serializers.ValidationError({"nit": "La identificación debe contener solo números."})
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
        prior_attempt = CompanySyncAttempt.objects.filter(
            request_identifier=attrs["request_id"], operation="CREATE", company__isnull=False,
        ).select_related("company", "company__owner_user").first()
        retry_company = prior_attempt.company if prior_attempt else None
        retrying_same_company = bool(
            retry_company
            and retry_company.environment == attrs["environment"]
            and retry_company.nit == attrs["nit"]
            and retry_company.email.lower() == attrs["email"]
        )
        nit_matches = Company.objects.filter(environment=attrs["environment"], nit=attrs["nit"], archived_at__isnull=True)
        email_matches = Company.objects.filter(environment=attrs["environment"], email__iexact=attrs["email"], archived_at__isnull=True)
        archived_owner_ids = list(
            Company.objects.filter(environment=attrs["environment"], archived_at__isnull=False)
            .filter(models.Q(nit=attrs["nit"]) | models.Q(email__iexact=attrs["email"]))
            .values_list("owner_user_id", flat=True)
        )
        user_matches = User.objects.filter(email__iexact=attrs["email"])
        if archived_owner_ids:
            user_matches = user_matches.exclude(pk__in=[uid for uid in archived_owner_ids if uid])
        if retrying_same_company:
            nit_matches = nit_matches.exclude(pk=retry_company.pk)
            email_matches = email_matches.exclude(pk=retry_company.pk)
            if retry_company.owner_user_id:
                user_matches = user_matches.exclude(pk=retry_company.owner_user_id)
        if nit_matches.exists():
            raise serializers.ValidationError({"nit": "Ya existe una empresa activa con esta identificación en este ambiente."})
        if email_matches.exists() or user_matches.exists():
            raise serializers.ValidationError({"email": "Ya existe una empresa o usuario activo con este correo."})
        if not has_valid_email_domain(attrs["email"]):
            raise serializers.ValidationError({"email": "El dominio del correo electrónico no existe en DNS."})
        if attrs.get("verification_digit") and not str(attrs["verification_digit"]).isdigit():
            raise serializers.ValidationError({"verification_digit": "El dígito de verificación debe ser numérico."})
        if not str(attrs.get("mobile", "")).startswith("+57") or len(str(attrs.get("mobile", "")).replace("+57", "")) != 10:
            raise serializers.ValidationError({"mobile": "El celular debe usar +57 y 10 dígitos."})
        phone_value = str(attrs.get("phone") or "").strip()
        if phone_value and (not phone_value.startswith("+57") or len(phone_value.replace("+57", "")) != 10):
            raise serializers.ValidationError({"phone": "El teléfono debe usar +57 y 10 dígitos."})
        if attrs["password"] != attrs["password_confirmation"]:
            raise serializers.ValidationError({"password_confirmation": "Las contraseñas no coinciden."})
        if not attrs["password"]:
            raise serializers.ValidationError({"password": "La contraseña temporal es obligatoria."})
        catalogs = fetch_catalogs(attrs.get("environment", MatiasConnection.ENVIRONMENT_SANDBOX))
        countries = {str(item.get("id") or item.get("value") or item.get("code") or item.get("uuid") or "") for item in catalogs["countries"]}
        departments = {str(item.get("id") or item.get("value") or item.get("code") or item.get("uuid") or "") for item in catalogs["departments"]}
        cities = {str(item.get("id") or item.get("value") or item.get("code") or item.get("uuid") or "") for item in catalogs["cities"]}
        identity_documents = {str(item.get("id") or "") for item in catalogs["identity_documents"]}
        organization_types = {str(item.get("id") or "") for item in catalogs["organization_types"]}
        accounting_regimes = {str(item.get("id") or "") for item in catalogs["accounting_regimes"]}
        fiscal_regimes = {str(item.get("id") or "") for item in catalogs["fiscal_regimes"]}
        if countries and str(attrs["country_id"]) not in countries:
            raise serializers.ValidationError({"country_id": "El país no existe en el catálogo del proveedor sincronizado."})
        if attrs.get("department_id") and departments and str(attrs["department_id"]) not in departments:
            raise serializers.ValidationError({"department_id": "El departamento no existe en el catálogo del proveedor sincronizado."})
        if cities and str(attrs["city_id"]) not in cities:
            raise serializers.ValidationError({"city_id": "La ciudad no existe en el catálogo del proveedor sincronizado."})
        if identity_documents and str(attrs["identity_document_id"]) not in identity_documents:
            raise serializers.ValidationError({"identity_document_id": "El tipo de identificación no existe en el catálogo del proveedor."})
        if organization_types and str(attrs["organization_type_id"]) not in organization_types:
            raise serializers.ValidationError({"organization_type_id": "El tipo de contribuyente no existe en el catálogo del proveedor."})
        if accounting_regimes and str(attrs["accounting_regime_id"]) not in accounting_regimes:
            raise serializers.ValidationError({"accounting_regime_id": "El régimen contable no existe en el catálogo del proveedor."})
        if fiscal_regimes and str(attrs["fiscal_regime_id"]) not in fiscal_regimes:
            raise serializers.ValidationError({"fiscal_regime_id": "La responsabilidad fiscal no existe en el catálogo del proveedor."})
        selected_city = next((item for item in catalogs["cities"] if str(item.get("id") or item.get("value") or item.get("code") or item.get("uuid") or "") == str(attrs["city_id"])), None)
        department_value = (selected_city or {}).get("department")
        if isinstance(department_value, dict):
            department_value = department_value.get("id") or department_value.get("code")
        city_department = str((selected_city or {}).get("department_id") or department_value or (selected_city or {}).get("departmentId") or "")
        if attrs.get("department_id") and city_department and city_department != str(attrs["department_id"]):
            raise serializers.ValidationError({"city_id": "La ciudad no corresponde al departamento seleccionado."})
        return attrs


class CompanyUpdateSerializer(serializers.Serializer):
    company_name = serializers.CharField(max_length=255, required=False)
    trade_name = serializers.CharField(max_length=250, required=False, allow_blank=True)
    nit = serializers.CharField(max_length=50, required=False)
    email = serializers.EmailField(required=False)
    identity_document_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    identity_document_code = serializers.CharField(max_length=20, required=False, allow_blank=True)
    identity_document_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    verification_digit = serializers.CharField(max_length=2, required=False, allow_blank=True)
    organization_type_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    organization_type_code = serializers.CharField(max_length=20, required=False, allow_blank=True)
    organization_type_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    accounting_regime_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    accounting_regime_code = serializers.CharField(max_length=20, required=False, allow_blank=True)
    accounting_regime_name = serializers.CharField(max_length=160, required=False, allow_blank=True)
    fiscal_regime_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    fiscal_regime_code = serializers.CharField(max_length=20, required=False, allow_blank=True)
    fiscal_regime_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    owner_first_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    owner_last_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    country_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    department_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    city_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    address = serializers.CharField(max_length=255, required=False, allow_blank=True)
    mobile = serializers.CharField(max_length=50, required=False, allow_blank=True)
    phone = serializers.CharField(max_length=50, required=False, allow_blank=True)
    notes = serializers.CharField(required=False, allow_blank=True)
    assigned_executive = serializers.CharField(max_length=120, required=False, allow_blank=True)
    access_email = serializers.EmailField(required=False, allow_blank=True)
    access_username = serializers.CharField(max_length=150, required=False, allow_blank=True)
    access_is_active = serializers.BooleanField(required=False)
    access_password = serializers.CharField(min_length=8, required=False, allow_blank=True, write_only=True, trim_whitespace=False)
    access_password_confirmation = serializers.CharField(required=False, allow_blank=True, write_only=True, trim_whitespace=False)
    environment = serializers.ChoiceField(choices=MatiasConnection.ENVIRONMENT_CHOICES, default=MatiasConnection.ENVIRONMENT_SANDBOX)

    def validate_nit(self, value):
        return normalize_nit(value)

    def validate_email(self, value):
        return normalize_email(value)

    def validate_access_email(self, value):
        return normalize_email(value) if value else ""

    def validate_access_username(self, value):
        cleaned = (value or "").strip().lower()
        if not cleaned:
            return ""
        if len(cleaned) < 3 or not all(ch.isalnum() or ch in "._-" for ch in cleaned):
            raise serializers.ValidationError("El usuario debe tener mínimo 3 caracteres (letras, números, ., _, -).")
        return cleaned

    def validate_verification_digit(self, value):
        if value and (not value.isdigit() or len(value) > 1):
            raise serializers.ValidationError("El dígito de verificación debe ser un número de un dígito.")
        return value

    def validate(self, attrs):
        pwd = attrs.get("access_password") or ""
        pwd_confirm = attrs.get("access_password_confirmation") or ""
        if pwd or pwd_confirm:
            if pwd != pwd_confirm:
                raise serializers.ValidationError({"access_password_confirmation": "Las contraseñas de acceso no coinciden."})
            from django.contrib.auth.password_validation import validate_password
            from django.core.exceptions import ValidationError as DjangoValidationError
            try:
                validate_password(pwd)
            except DjangoValidationError as exc:
                raise serializers.ValidationError({"access_password": exc.messages[0]})
        return attrs


class CompanySettingSerializer(serializers.Serializer):
    setting_id = serializers.IntegerField(min_value=1)
    setting_value = serializers.CharField(allow_blank=True)
    environment = serializers.ChoiceField(choices=MatiasConnection.ENVIRONMENT_CHOICES, default=MatiasConnection.ENVIRONMENT_SANDBOX)


class MatiasCatalogSerializer(serializers.Serializer):
    environment = serializers.ChoiceField(choices=MatiasConnection.ENVIRONMENT_CHOICES, default=MatiasConnection.ENVIRONMENT_SANDBOX)


def fetch_catalogs(environment):
    from apps.dian.payment_means import normalize_payment_means_catalog

    connection = get_connection(environment)
    catalogs = {}
    for key, endpoint in (("countries", "/countries"), ("departments", "/departments"), ("cities", "/cities"), ("identity_documents", "/identity-documents"), ("organization_types", "/organization-type"), ("accounting_regimes", "/accounting-regime"), ("fiscal_regimes", "/fiscal-regime"), ("payment_means", "/payment-means")):
        sync = connection.catalog_syncs.filter(endpoint=endpoint).first()
        if sync and sync.catalog_data:
            catalogs[key] = sync.catalog_data
            continue
        response = matias_request(connection, endpoint)
        catalogs[key] = get_records(response["data"]) if response["ok"] else []
    catalogs["payment_means"] = normalize_payment_means_catalog(catalogs.get("payment_means"))
    return catalogs
