from __future__ import annotations

from django.db.models import Q
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.contacts.models import CommercialContact
from apps.suppliers.models import SupplierProfile
from apps.suppliers.serializers import SupplierProfileSerializer, SupplierWriteSerializer
from apps.tenants.models import TenantUser
from apps.tenants.portal_access import resolve_portal_company

SUPPLIER_WRITE_ROLES = {TenantUser.Role.OWNER, TenantUser.Role.ADMIN, TenantUser.Role.WAREHOUSE}


class SupplierListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        qs = SupplierProfile.objects.select_related("contact").filter(
            company=company,
            environment=company.environment,
        )
        base_qs = qs
        query = str(request.query_params.get("query") or "").strip()
        obligation = str(request.query_params.get("obligation") or "").strip()
        residence = str(request.query_params.get("residence") or "").strip()
        active = request.query_params.get("is_active")

        if query:
            qs = qs.filter(
                Q(contact__company_name__icontains=query)
                | Q(contact__dni__icontains=query)
                | Q(commercial_name__icontains=query)
                | Q(internal_code__icontains=query)
            )
        if obligation:
            qs = qs.filter(invoicing_obligation=obligation)
        if residence:
            qs = qs.filter(tax_residence=residence)
        if active in {"true", "1"}:
            qs = qs.filter(is_active=True)
        elif active in {"false", "0"}:
            qs = qs.filter(is_active=False)

        kpis = {
            "total": base_qs.count(),
            "active": base_qs.filter(is_active=True).count(),
            "not_obligated": base_qs.filter(
                is_active=True, invoicing_obligation=SupplierProfile.OBLIGATION_NOT_OBLIGATED
            ).count(),
            "non_resident": base_qs.filter(
                is_active=True, tax_residence=SupplierProfile.RESIDENCE_NON_RESIDENT
            ).count(),
        }
        return Response(
            {
                "kpis": kpis,
                "results": SupplierProfileSerializer(qs[:100], many=True).data,
            }
        )

    def post(self, request):
        company, _, _ = resolve_portal_company(request, allowed_roles=SUPPLIER_WRITE_ROLES)
        serializer = SupplierWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        profile = serializer.save_for_company(company=company, user=request.user)
        return Response(SupplierProfileSerializer(profile).data, status=status.HTTP_201_CREATED)


class SupplierDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, supplier_id):
        company, _, _ = resolve_portal_company(request)
        profile = (
            SupplierProfile.objects.select_related("contact")
            .filter(id=supplier_id, company=company, environment=company.environment)
            .first()
        )
        if not profile:
            return Response({"detail": "Proveedor no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        return Response(SupplierProfileSerializer(profile).data)

    def put(self, request, supplier_id):
        company, _, _ = resolve_portal_company(request, allowed_roles=SUPPLIER_WRITE_ROLES)
        profile = (
            SupplierProfile.objects.select_related("contact")
            .filter(id=supplier_id, company=company, environment=company.environment)
            .first()
        )
        if not profile:
            return Response({"detail": "Proveedor no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        serializer = SupplierWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        updated = serializer.save_for_company(company=company, user=request.user, instance=profile)
        return Response(SupplierProfileSerializer(updated).data)


class SupplierToggleActiveView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, supplier_id):
        company, _, _ = resolve_portal_company(request, allowed_roles=SUPPLIER_WRITE_ROLES)
        profile = SupplierProfile.objects.filter(
            id=supplier_id, company=company, environment=company.environment
        ).first()
        if not profile:
            return Response({"detail": "Proveedor no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        profile.is_active = not profile.is_active
        profile.save(update_fields=["is_active", "updated_at"])
        return Response(SupplierProfileSerializer(profile).data)


class SupplierLookupNitView(APIView):
    """Busca coincidencias internas en terceros/proveedores sin deducir obligación de facturar."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        dni = str(request.data.get("dni") or "").strip()
        if not dni:
            return Response({"detail": "Indica un número de identificación."}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        existing_supplier = (
            SupplierProfile.objects.select_related("contact")
            .filter(company=company, environment=company.environment, contact__dni=dni)
            .first()
        )
        if existing_supplier:
            return Response({"found": True, "source": "supplier", "supplier": SupplierProfileSerializer(existing_supplier).data})

        existing_contact = CommercialContact.objects.filter(tenant=company.tenant, dni=dni).first()
        if existing_contact:
            return Response(
                {
                    "found": True,
                    "source": "contact",
                    "contact": {
                        "identity_document_id": existing_contact.identity_document_id,
                        "dni": existing_contact.dni,
                        "verification_digit": existing_contact.verification_digit,
                        "company_name": existing_contact.company_name,
                        "type_organization_id": existing_contact.type_organization_id,
                        "email": existing_contact.email,
                        "mobile": existing_contact.mobile,
                        "country_id": existing_contact.country_id,
                        "city_id": existing_contact.city_id,
                        "city_name": existing_contact.city_name,
                        "address": existing_contact.address,
                        "postal_code": existing_contact.postal_code,
                    },
                }
            )
        return Response({"found": False, "source": "none"})
