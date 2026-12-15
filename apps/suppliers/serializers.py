from __future__ import annotations

from django.db import transaction
from django.utils import timezone
from rest_framework import serializers

from apps.contacts.models import CommercialContact
from apps.suppliers.models import SupplierProfile


class SupplierProfileSerializer(serializers.ModelSerializer):
    identity_document_id = serializers.CharField(source="contact.identity_document_id", read_only=True)
    identity_document_code = serializers.CharField(source="contact.identity_document_code", read_only=True)
    identity_document_name = serializers.CharField(source="contact.identity_document_name", read_only=True)
    dni = serializers.CharField(source="contact.dni", read_only=True)
    verification_digit = serializers.CharField(source="contact.verification_digit", read_only=True)
    company_name = serializers.CharField(source="contact.company_name", read_only=True)
    type_organization_id = serializers.IntegerField(source="contact.type_organization_id", read_only=True)
    email = serializers.EmailField(source="contact.email", read_only=True)
    mobile = serializers.CharField(source="contact.mobile", read_only=True)
    country_id = serializers.CharField(source="contact.country_id", read_only=True)
    country_name = serializers.CharField(source="contact.country_name", read_only=True)
    department_id = serializers.CharField(source="contact.department_id", read_only=True)
    department_name = serializers.CharField(source="contact.department_name", read_only=True)
    city_id = serializers.CharField(source="contact.city_id", read_only=True)
    city_name = serializers.CharField(source="contact.city_name", read_only=True)
    address = serializers.CharField(source="contact.address", read_only=True)
    postal_code = serializers.CharField(source="contact.postal_code", read_only=True)
    tax_regime_id = serializers.CharField(source="contact.tax_regime_id", read_only=True)
    tax_level_id = serializers.CharField(source="contact.tax_level_id", read_only=True)
    contact_type = serializers.CharField(source="contact.contact_type", read_only=True)
    is_eligible_support_document = serializers.SerializerMethodField()

    class Meta:
        model = SupplierProfile
        fields = [
            "id",
            "contact_id",
            "environment",
            "internal_code",
            "tax_residence",
            "invoicing_obligation",
            "vat_condition",
            "commercial_name",
            "phone",
            "commercial_contact_name",
            "economic_activity",
            "verification_date",
            "verification_source",
            "classification_confirmed",
            "rut_reference",
            "notes",
            "history",
            "is_active",
            "created_at",
            "updated_at",
            "identity_document_id",
            "identity_document_code",
            "identity_document_name",
            "dni",
            "verification_digit",
            "company_name",
            "type_organization_id",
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
            "tax_level_id",
            "contact_type",
            "is_eligible_support_document",
        ]

    def get_is_eligible_support_document(self, obj: SupplierProfile) -> bool:
        return obj.is_active and obj.invoicing_obligation == SupplierProfile.OBLIGATION_NOT_OBLIGATED


class SupplierWriteSerializer(serializers.Serializer):
    identity_document_id = serializers.CharField(default="3")
    identity_document_code = serializers.CharField(required=False, allow_blank=True, default="")
    identity_document_name = serializers.CharField(required=False, allow_blank=True, default="")
    dni = serializers.CharField(max_length=30)
    verification_digit = serializers.CharField(required=False, allow_blank=True, default="")
    company_name = serializers.CharField(max_length=255)
    type_organization_id = serializers.IntegerField(default=2)
    email = serializers.EmailField(required=False, allow_blank=True, default="")
    mobile = serializers.CharField(required=False, allow_blank=True, default="")
    country_id = serializers.CharField(required=False, default="45")
    country_name = serializers.CharField(required=False, allow_blank=True, default="Colombia")
    department_id = serializers.CharField(required=False, allow_blank=True, default="")
    department_name = serializers.CharField(required=False, allow_blank=True, default="")
    city_id = serializers.CharField(required=False, allow_blank=True, default="")
    city_name = serializers.CharField(required=False, allow_blank=True, default="")
    address = serializers.CharField(required=False, allow_blank=True, default="")
    postal_code = serializers.CharField(required=False, allow_blank=True, default="000000")
    tax_regime_id = serializers.CharField(required=False, default="2")
    tax_level_id = serializers.CharField(required=False, default="5")

    internal_code = serializers.CharField(required=False, allow_blank=True, default="")
    tax_residence = serializers.ChoiceField(
        choices=SupplierProfile.RESIDENCE_CHOICES,
        default=SupplierProfile.RESIDENCE_RESIDENT,
    )
    invoicing_obligation = serializers.ChoiceField(
        choices=SupplierProfile.OBLIGATION_CHOICES,
        default=SupplierProfile.OBLIGATION_PENDING,
    )
    vat_condition = serializers.CharField(required=False, allow_blank=True, default="no_responsable")
    commercial_name = serializers.CharField(required=False, allow_blank=True, default="")
    phone = serializers.CharField(required=False, allow_blank=True, default="")
    commercial_contact_name = serializers.CharField(required=False, allow_blank=True, default="")
    economic_activity = serializers.CharField(required=False, allow_blank=True, default="")
    verification_source = serializers.CharField(required=False, allow_blank=True, default="")
    classification_confirmed = serializers.BooleanField(default=False)
    rut_reference = serializers.CharField(required=False, allow_blank=True, default="")
    notes = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        residence = attrs.get("tax_residence")
        if residence == SupplierProfile.RESIDENCE_NON_RESIDENT:
            if not attrs.get("country_id") or str(attrs.get("country_id")) == "45":
                raise serializers.ValidationError(
                    {"country_id": "Para proveedores no residentes indica el país extranjero (distinto de Colombia)."}
                )
            if not str(attrs.get("address") or "").strip():
                raise serializers.ValidationError(
                    {"address": "La dirección extranjera es obligatoria para proveedores no residentes (DSAJ17b)."}
                )
            if not str(attrs.get("city_name") or "").strip():
                raise serializers.ValidationError(
                    {"city_name": "La ciudad extranjera es obligatoria para proveedores no residentes."}
                )
            # No enviar city_id colombiano para ciudad extranjera.
            attrs["city_id"] = ""
            attrs["department_id"] = ""
        return attrs

    def save_for_company(self, *, company, user=None, instance: SupplierProfile | None = None) -> SupplierProfile:
        data = self.validated_data
        dni = str(data["dni"]).strip()
        email = str(data.get("email") or "").strip() or f"proveedor-{dni}@sin-correo.local"
        with transaction.atomic():
            if instance is not None:
                contact = instance.contact
                if contact.dni != dni and CommercialContact.objects.filter(tenant=company.tenant, dni=dni).exclude(pk=contact.pk).exists():
                    raise serializers.ValidationError({"dni": "Ya existe un tercero con este número de identificación."})
            else:
                contact = CommercialContact.objects.filter(tenant=company.tenant, dni=dni).first()

            contact_fields = {
                "identity_document_id": str(data.get("identity_document_id") or "3"),
                "identity_document_code": str(data.get("identity_document_code") or ""),
                "identity_document_name": str(data.get("identity_document_name") or ""),
                "dni": dni,
                "verification_digit": str(data.get("verification_digit") or ""),
                "company_name": str(data["company_name"]).strip(),
                "type_organization_id": int(data.get("type_organization_id") or 2),
                "email": email,
                "mobile": str(data.get("mobile") or ""),
                "country_id": str(data.get("country_id") or "45"),
                "country_name": str(data.get("country_name") or ""),
                "department_id": str(data.get("department_id") or ""),
                "department_name": str(data.get("department_name") or ""),
                "city_id": str(data.get("city_id") or ""),
                "city_name": str(data.get("city_name") or ""),
                "address": str(data.get("address") or ""),
                "postal_code": str(data.get("postal_code") or "000000"),
                "tax_regime_id": str(data.get("tax_regime_id") or "2"),
                "tax_level_id": str(data.get("tax_level_id") or "5"),
            }
            if contact is None:
                contact = CommercialContact.objects.create(
                    tenant=company.tenant,
                    contact_type=CommercialContact.TYPE_SUPPLIER,
                    created_by=user,
                    **contact_fields,
                )
            else:
                for k, v in contact_fields.items():
                    setattr(contact, k, v)
                if contact.contact_type == CommercialContact.TYPE_CUSTOMER:
                    contact.contact_type = CommercialContact.TYPE_BOTH
                contact.save()

            now_iso = timezone.now().isoformat()
            prev_obligation = instance.invoicing_obligation if instance else None
            new_obligation = data.get("invoicing_obligation", SupplierProfile.OBLIGATION_PENDING)
            history = list(instance.history or []) if instance else []
            if instance is None or prev_obligation != new_obligation or data.get("classification_confirmed"):
                history.append(
                    {
                        "at": now_iso,
                        "actor": getattr(user, "email", "") or "sistema",
                        "action": "classification_updated" if instance else "created",
                        "invoicing_obligation": new_obligation,
                        "tax_residence": data.get("tax_residence"),
                        "source": data.get("verification_source") or "confirmacion_usuario",
                    }
                )

            profile_defaults = {
                "internal_code": data.get("internal_code", ""),
                "tax_residence": data.get("tax_residence", SupplierProfile.RESIDENCE_RESIDENT),
                "invoicing_obligation": new_obligation,
                "vat_condition": data.get("vat_condition", "no_responsable"),
                "commercial_name": data.get("commercial_name", ""),
                "phone": data.get("phone", ""),
                "commercial_contact_name": data.get("commercial_contact_name", ""),
                "economic_activity": data.get("economic_activity", ""),
                "verification_date": timezone.now() if data.get("classification_confirmed") else (instance.verification_date if instance else None),
                "verification_source": data.get("verification_source", ""),
                "classification_confirmed": bool(data.get("classification_confirmed")),
                "rut_reference": data.get("rut_reference", ""),
                "notes": data.get("notes", ""),
                "history": history[-30:],
            }
            if instance is not None:
                for k, v in profile_defaults.items():
                    setattr(instance, k, v)
                instance.save()
                return instance

            profile, _ = SupplierProfile.objects.update_or_create(
                company=company,
                environment=company.environment,
                contact=contact,
                defaults={**profile_defaults, "created_by": user, "is_active": True},
            )
            return profile
