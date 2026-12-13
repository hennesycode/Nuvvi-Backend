from rest_framework import serializers

from apps.companies.serializers import fetch_catalogs
from .models import CommercialContact


def calculate_nit_dv(dni: str) -> str:
    digits = "".join(ch for ch in str(dni or "") if ch.isdigit())
    if not digits or len(digits) > 15:
        return ""
    weights = [71, 67, 59, 53, 47, 43, 41, 37, 29, 23, 19, 17, 13, 7, 3]
    padded = digits.zfill(15)
    total = sum(int(ch) * w for ch, w in zip(padded, weights))
    remainder = total % 11
    return str(remainder if remainder in (0, 1) else 11 - remainder)


class CommercialContactSerializer(serializers.ModelSerializer):
    type_organization_label = serializers.SerializerMethodField()
    matias_customer_preview = serializers.SerializerMethodField()

    class Meta:
        model = CommercialContact
        fields = [
            "id",
            "tenant",
            "contact_type",
            "identity_document_id",
            "identity_document_code",
            "identity_document_name",
            "dni",
            "verification_digit",
            "company_name",
            "type_organization_id",
            "type_organization_label",
            "email",
            "mobile",
            "country_id",
            "country_name",
            "department_id",
            "department_name",
            "city_id",
            "city_name",
            "address",
            "postal_code",
            "tax_regime_id",
            "tax_regime_name",
            "tax_level_id",
            "tax_level_name",
            "merchant_registration",
            "is_active",
            "matias_customer_preview",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "tenant", "created_at", "updated_at", "type_organization_label", "matias_customer_preview"]

    def get_type_organization_label(self, obj) -> str:
        return "Persona Jurídica" if obj.type_organization_id == 1 else "Persona Natural"

    def get_matias_customer_preview(self, obj) -> dict:
        return obj.to_matias_customer_payload()

    def validate_dni(self, value):
        cleaned = "".join(ch for ch in str(value or "") if ch.isdigit())
        if len(cleaned) < 5 or len(cleaned) > 15:
            raise serializers.ValidationError("El número de identificación debe tener entre 5 y 15 dígitos sin dígito de verificación.")
        return cleaned

    def validate_email(self, value):
        return (value or "").strip().lower()

    def validate_type_organization_id(self, value):
        if value not in (1, 2):
            raise serializers.ValidationError("El tipo de persona debe ser 1 (Persona Jurídica) o 2 (Persona Natural).")
        return value

    def validate(self, attrs):
        tenant = self.context.get("tenant") or (self.instance.tenant if self.instance else None)
        dni = attrs.get("dni", getattr(self.instance, "dni", ""))
        if tenant and dni:
            qs = CommercialContact.objects.filter(tenant=tenant, dni=dni)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError({"dni": "Ya existe un cliente comercial con esta identificación en tu empresa."})

        country_id = str(attrs.get("country_id", getattr(self.instance, "country_id", "45")) or "45")
        city_id = str(attrs.get("city_id", getattr(self.instance, "city_id", "")) or "")
        postal_code = str(attrs.get("postal_code", getattr(self.instance, "postal_code", "000000")) or "000000").strip()
        if country_id == "45":
            if not city_id:
                raise serializers.ValidationError({"city_id": "El municipio es obligatorio para Colombia."})
            if not postal_code:
                attrs["postal_code"] = "000000"

        # Auto-calculate verification digit for NIT/CC (id/code 6, 31, 3, 13 or abbreviation NIT/CC)
        doc_code = str(attrs.get("identity_document_code", getattr(self.instance, "identity_document_code", "")) or "").upper()
        doc_name = str(attrs.get("identity_document_name", getattr(self.instance, "identity_document_name", "")) or "").upper()
        doc_id = str(attrs.get("identity_document_id", getattr(self.instance, "identity_document_id", "")) or "")
        applies_dv = (
            doc_code in ("31", "13", "NIT", "CC")
            or doc_id in ("6", "3")
            or "NIT" in doc_name
            or "CEDULA" in doc_name
            or "CÉDULA" in doc_name
        )
        if applies_dv and dni:
            attrs["verification_digit"] = calculate_nit_dv(dni)
        elif "dni" in attrs and not applies_dv:
            attrs.setdefault("verification_digit", "")

        # Validate against synced MATIAS catalogs if available
        environment = self.context.get("environment", "sandbox")
        catalogs = fetch_catalogs(environment)
        if catalogs.get("identity_documents") and "identity_document_id" in attrs:
            valid_ids = {str(item.get("id") or "") for item in catalogs["identity_documents"]}
            if valid_ids and str(attrs["identity_document_id"]) not in valid_ids:
                raise serializers.ValidationError({"identity_document_id": "Tipo de identificación no válido en el catálogo MATIAS."})
        if catalogs.get("cities") and "city_id" in attrs and attrs["city_id"]:
            valid_cities = {str(item.get("id") or item.get("value") or "") for item in catalogs["cities"]}
            if valid_cities and str(attrs["city_id"]) not in valid_cities:
                raise serializers.ValidationError({"city_id": "Municipio no válido en el catálogo MATIAS."})

        return attrs
