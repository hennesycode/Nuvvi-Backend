"""API exclusiva de Superadmin para facturación propia de NUVVI (Casa de Software).

Permite:
- Consultar/actualizar el emisor propio (``is_platform_issuer=True``) y sincronizarlo
  desde MATIAS (``GET /company`` sin ``client_uuid``).
- Consultar el consumo propio (sin límite local) y la bolsa global Casa de Software
  en MATIAS (``GET /memberships/summary`` sin ``client_uuid``).
- Crear/editar borradores de facturas de servicios sin inventario (``product=None``, ``variant=None``),
  con recálculo monetario exacto en backend (``Decimal``).
"""
from __future__ import annotations

from decimal import Decimal
import uuid

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.audit.models import AuditLog
from apps.audit.services import write_audit_log
from apps.companies.models import Company

from .models import SalesInvoice, SalesInvoiceLine, SalesInvoiceLineTax, SalesInvoicePayment
from .money import MoneyError, compute_document
from .platform_issuer import (
    apply_catalog_labels_from_ids,
    get_or_init_platform_issuer,
    get_platform_pool_summary,
    resolve_platform_environment,
    serialize_platform_issuer,
    sync_platform_issuer_from_matias,
)
from .serializers import SalesInvoiceSerializer


class IsPlatformSuperadmin(IsAuthenticated):
    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        user = request.user
        return bool(getattr(user, "is_superuser", False) or getattr(user, "admin_role", "") == "superadmin")


class PlatformIssuerUpdateSerializer(serializers.Serializer):
    legal_name = serializers.CharField(max_length=255, required=False)
    trade_name = serializers.CharField(max_length=250, required=False, allow_blank=True)
    nit = serializers.CharField(max_length=50, required=False)
    verification_digit = serializers.CharField(max_length=2, required=False, allow_blank=True)
    email = serializers.EmailField(required=False)
    owner_first_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    owner_last_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    identity_document_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    identity_document_code = serializers.CharField(max_length=20, required=False, allow_blank=True)
    identity_document_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    organization_type_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    organization_type_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    accounting_regime_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    accounting_regime_code = serializers.CharField(max_length=20, required=False, allow_blank=True)
    accounting_regime_name = serializers.CharField(max_length=160, required=False, allow_blank=True)
    fiscal_regime_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    fiscal_regime_code = serializers.CharField(max_length=20, required=False, allow_blank=True)
    fiscal_regime_name = serializers.CharField(max_length=160, required=False, allow_blank=True)
    country_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    department_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    city_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    address = serializers.CharField(max_length=255, required=False, allow_blank=True)
    mobile = serializers.CharField(max_length=50, required=False, allow_blank=True)
    phone = serializers.CharField(max_length=50, required=False, allow_blank=True)
    notes = serializers.CharField(required=False, allow_blank=True)


class ServiceLineInputSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=200)
    description = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    quantity = serializers.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0.0001"))
    unit_price = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal("0.00"))
    unit_code = serializers.CharField(max_length=20, required=False, default="94")
    unit_name = serializers.CharField(max_length=60, required=False, default="Unidad")
    tax_rate = serializers.DecimalField(max_digits=6, decimal_places=2, required=False, default=Decimal("0.00"), min_value=Decimal("0.00"), max_value=Decimal("100.00"))
    price_includes_tax = serializers.BooleanField(required=False, default=False)
    discount_percent = serializers.DecimalField(max_digits=6, decimal_places=2, required=False, default=Decimal("0.00"), min_value=Decimal("0.00"), max_value=Decimal("100.00"))


class ServiceCustomerInputSerializer(serializers.Serializer):
    company_name = serializers.CharField(max_length=255)
    dni = serializers.CharField(max_length=30)
    email = serializers.EmailField(required=False, allow_blank=True, default="")
    identity_document_id = serializers.CharField(max_length=20, required=False, allow_blank=True, default="")
    identity_document_code = serializers.CharField(max_length=20, required=False, allow_blank=True, default="NIT")
    verification_digit = serializers.CharField(max_length=2, required=False, allow_blank=True, default="")
    type_organization_id = serializers.IntegerField(required=False, default=1)
    tax_regime_id = serializers.CharField(max_length=20, required=False, allow_blank=True, default="2")
    tax_level_id = serializers.CharField(max_length=20, required=False, allow_blank=True, default="5")
    country_id = serializers.CharField(max_length=20, required=False, allow_blank=True, default="45")
    department_id = serializers.CharField(max_length=20, required=False, allow_blank=True, default="")
    city_id = serializers.CharField(max_length=20, required=False, allow_blank=True, default="")
    department_name = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    city_name = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    address = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    mobile = serializers.CharField(max_length=50, required=False, allow_blank=True, default="")


class ServiceInvoiceInputSerializer(serializers.Serializer):
    environment = serializers.ChoiceField(choices=["sandbox", "production"], required=False)
    customer = ServiceCustomerInputSerializer()
    lines = ServiceLineInputSerializer(many=True, min_length=1)
    payment_terms = serializers.ChoiceField(choices=["cash", "credit"], required=False, default="cash")
    means_payment_id = serializers.IntegerField(required=False, default=47)
    credit_due_date = serializers.DateField(required=False, allow_null=True)
    credit_days = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    notes = serializers.CharField(required=False, allow_blank=True, default="")
    payment_reference = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    subscription_id = serializers.IntegerField(required=False, allow_null=True)


def _save_service_invoice(data: dict, *, company: Company, actor, instance: SalesInvoice | None = None) -> SalesInvoice:
    cust = data["customer"]
    dni_digits = "".join(ch for ch in str(cust.get("dni") or "") if ch.isdigit())
    if not dni_digits:
        raise serializers.ValidationError({"customer": {"dni": "Ingresa un NIT o cédula válido (solo dígitos)."}})

    prepared_lines = []
    meta_lines = []
    for raw in data["lines"]:
        tax_rate = Decimal(str(raw.get("tax_rate") or "0.00"))
        has_tax = tax_rate > Decimal("0")
        taxes = (
            [{"tax_id": "1", "code": "01", "name": "IVA", "rate": tax_rate, "fixed_amount": Decimal("0")}]
            if has_tax
            else []
        )
        discount_pct = Decimal(str(raw.get("discount_percent") or "0.00"))
        prepared_lines.append(
            {
                "quantity": raw["quantity"],
                "unit_price": raw["unit_price"],
                "price_includes_tax": bool(raw.get("price_includes_tax")),
                "taxes": taxes,
                "discount_type": "percent" if discount_pct > 0 else "",
                "discount_value": discount_pct,
                "tax_behavior": "taxed" if has_tax else "excluded",
            }
        )
        meta_lines.append(raw)

    try:
        computed = compute_document(prepared_lines, {})
    except MoneyError as exc:
        raise serializers.ValidationError({"detail": str(exc)})

    customer_snapshot = {
        **cust,
        "dni": dni_digits,
        "skip_inventory_deduction": True,
        "source": "admin_platform_service_invoice",
    }
    sub_id = data.get("subscription_id")
    if sub_id is not None:
        from apps.subscriptions.models import Subscription

        sub = Subscription.objects.filter(pk=sub_id).only("id", "requires_electronic_invoice").first()
        if sub is None:
            raise serializers.ValidationError({"subscription_id": "La suscripción indicada no existe."})
        if not sub.requires_electronic_invoice:
            raise serializers.ValidationError(
                {"subscription_id": "Esta suscripción está configurada para no facturarse electrónicamente."}
            )
        customer_snapshot["subscription_id"] = sub.id
        customer_snapshot["requires_electronic_invoice"] = True

    with transaction.atomic():
        if instance is not None:
            if instance.status != SalesInvoice.STATUS_DRAFT:
                raise serializers.ValidationError({"detail": "Solo se pueden editar facturas en borrador."})
            invoice = SalesInvoice.objects.select_for_update().get(pk=instance.pk)
            invoice.version += 1
            invoice.lines.all().delete()
            invoice.payments.all().delete()
            invoice.preparations.filter(status="prepared").update(status="invalidated", invalidated_at=timezone.now())
        else:
            invoice = SalesInvoice(
                company=company,
                environment=company.environment,
                status=SalesInvoice.STATUS_DRAFT,
                client_uuid=uuid.uuid4(),
                quota_state="platform_unlimited",
                inventory_state="skipped",
                created_by=actor,
                version=1,
            )

        invoice.customer = None
        invoice.customer_name = cust["company_name"].strip()
        invoice.customer_dni = dni_digits
        invoice.customer_snapshot = customer_snapshot
        invoice.notes = (data.get("notes") or "").strip()
        invoice.payment_terms = data.get("payment_terms") or SalesInvoice.PAYMENT_CASH
        invoice.credit_due_date = data.get("credit_due_date") if invoice.payment_terms == "credit" else None
        invoice.credit_days = data.get("credit_days") if invoice.payment_terms == "credit" else None
        invoice.subtotal_gross = computed["subtotal_gross"]
        invoice.line_discount_total = computed["line_discount_total"]
        invoice.global_discount_total = computed["global_discount_total"]
        invoice.subtotal_net = computed["subtotal_net"]
        invoice.tax_total = computed["tax_total"]
        invoice.total = computed["total"]
        invoice.currency = "COP"
        invoice.save()

        for idx, (meta, calc) in enumerate(zip(meta_lines, computed["lines"])):
            tax_rate = Decimal(str(meta.get("tax_rate") or "0.00"))
            has_tax = tax_rate > Decimal("0")
            line = SalesInvoiceLine.objects.create(
                invoice=invoice,
                product=None,
                variant=None,
                product_name=meta["name"].strip(),
                variant_sku="SERVICIO",
                variant_label="",
                description=(meta.get("description") or meta["name"]).strip(),
                unit_code=meta.get("unit_code") or "94",
                unit_name=meta.get("unit_name") or "Unidad",
                tax_behavior="taxed" if has_tax else "excluded",
                quantity=meta["quantity"],
                unit_price=meta["unit_price"],
                net_unit_price=calc["net_unit_price"],
                price_includes_tax=bool(meta.get("price_includes_tax")),
                gross_amount=calc["gross_amount"],
                discount_percent=Decimal(str(meta.get("discount_percent") or "0.00")),
                discount_amount=calc["discount_amount"],
                global_discount_amount=calc["global_discount_amount"],
                net_amount=calc["net_amount"],
                tax_amount=calc["tax_amount"],
                total=calc["total"],
                position=idx,
            )
            for tax in calc["taxes"]:
                SalesInvoiceLineTax.objects.create(
                    line=line,
                    tax_id=tax["tax_id"],
                    code=tax["code"],
                    name=tax["name"],
                    rate=tax["rate"],
                    kind=tax["kind"],
                    taxable_base=tax["taxable_base"],
                    amount=tax["amount"],
                )

        from apps.dian.payment_means import resolve_payment_mean_name

        is_credit = invoice.payment_terms == SalesInvoice.PAYMENT_CREDIT
        means_id = int(data.get("means_payment_id") or 47)
        means_name = resolve_payment_mean_name(means_id) or "Transferencia débito bancaria"
        SalesInvoicePayment.objects.create(
            invoice=invoice,
            payment_method_id=2 if is_credit else 1,
            means_payment_id=means_id,
            means_payment_name=means_name,
            value_paid=computed["total"],
            reference=(data.get("payment_reference") or "").strip(),
            due_date=invoice.credit_due_date,
            duration_days=invoice.credit_days,
            position=0,
        )

    return invoice


class PlatformIssuerView(APIView):
    permission_classes = [IsPlatformSuperadmin]

    def get(self, request):
        env = resolve_platform_environment(request.query_params.get("environment"))
        return Response(get_platform_pool_summary(env))

    def patch(self, request):
        env = resolve_platform_environment(request.query_params.get("environment") or request.data.get("environment"))
        company, _ = get_or_init_platform_issuer(env, actor=request.user)
        serializer = PlatformIssuerUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)

        updates: list[str] = []
        for field, value in serializer.validated_data.items():
            if field == "nit":
                value = "".join(ch for ch in str(value) if ch.isdigit())
                if not value:
                    return Response({"nit": "Ingresa solo dígitos sin puntos ni comas."}, status=status.HTTP_400_BAD_REQUEST)
                if Company.objects.filter(environment=env, nit=value).exclude(pk=company.pk).exists():
                    return Response({"nit": "Ya existe otra empresa con ese documento en este ambiente."}, status=status.HTTP_400_BAD_REQUEST)
            if field == "email":
                value = str(value).strip().lower()
                if Company.objects.filter(environment=env, email__iexact=value).exclude(pk=company.pk).exists():
                    return Response({"email": "Ya existe otra empresa con ese correo en este ambiente."}, status=status.HTTP_400_BAD_REQUEST)
            if getattr(company, field) != value:
                setattr(company, field, value)
                updates.append(field)

        # Automatically resolve official MATIAS catalog code & name for any updated ID
        apply_catalog_labels_from_ids(company, env, updates)

        if updates:
            updates.append("updated_at")
            company.save(update_fields=list(dict.fromkeys(updates)))
            write_audit_log(
                request=request,
                actor=request.user,
                action="platform_issuer_updated",
                entity="companies.Company",
                entity_id=company.id,
                status=AuditLog.STATUS_SUCCESS,
                message="Datos locales del emisor Casa de Software actualizados.",
                metadata={"environment": env, "updated_fields": updates},
            )
        return Response({"company": serialize_platform_issuer(company), "updated_fields": updates})


class PlatformIssuerSyncView(APIView):
    permission_classes = [IsPlatformSuperadmin]

    def post(self, request):
        env = resolve_platform_environment(request.data.get("environment") or request.query_params.get("environment"))
        result = sync_platform_issuer_from_matias(env, actor=request.user)
        return Response(result, status=status.HTTP_200_OK)


class PlatformServiceInvoiceView(APIView):
    permission_classes = [IsPlatformSuperadmin]

    def post(self, request):
        serializer = ServiceInvoiceInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        env = resolve_platform_environment(serializer.validated_data.get("environment") or request.query_params.get("environment"))
        company, _ = get_or_init_platform_issuer(env, actor=request.user)
        invoice = _save_service_invoice(serializer.validated_data, company=company, actor=request.user)
        return Response(SalesInvoiceSerializer(invoice).data, status=status.HTTP_201_CREATED)


class PlatformServiceInvoiceDetailView(APIView):
    permission_classes = [IsPlatformSuperadmin]

    def put(self, request, invoice_id):
        invoice = get_object_or_404(SalesInvoice.objects.select_related("company"), pk=invoice_id)
        if not invoice.company.is_platform_issuer:
            raise PermissionDenied("Solo aplica a facturas propias de la Casa de Software.")
        serializer = ServiceInvoiceInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        updated = _save_service_invoice(serializer.validated_data, company=invoice.company, actor=request.user, instance=invoice)
        return Response(SalesInvoiceSerializer(updated).data)


class PlatformInvoiceCatalogView(APIView):
    """Catálogo unificado para /admin/facturacion/nueva: clientes, planes, combos y catálogos DIAN."""
    permission_classes = [IsPlatformSuperadmin]

    def get(self, request):
        from apps.companies.serializers import fetch_catalogs
        from apps.plans.models import Plan, PlanBundle

        env = resolve_platform_environment(request.query_params.get("environment"))
        platform_company, _ = get_or_init_platform_issuer(env, actor=request.user)

        # 1. Clientes: empresas registradas en NUVVI + clientes facturados previamente por NUVVI
        seen_dnis: set[str] = set()
        clients: list[dict] = []

        company_rows = (
            Company.objects.filter(environment=env, is_platform_issuer=False, archived_at__isnull=True)
            .order_by("legal_name")[:200]
        )
        for c in company_rows:
            dni = "".join(ch for ch in str(c.nit or "") if ch.isdigit())
            if dni:
                seen_dnis.add(dni)
            clients.append(
                {
                    "key": f"company:{c.id}",
                    "source": "nuvvi_client",
                    "company_name": c.legal_name,
                    "dni": dni or c.nit,
                    "verification_digit": c.verification_digit or "",
                    "email": c.email or "",
                    "mobile": c.mobile or c.phone or "",
                    "address": c.address or "",
                    "identity_document_id": c.identity_document_id or "",
                    "identity_document_code": c.identity_document_code or "NIT",
                    "type_organization_id": 1 if "jur" in (c.organization_type_name or "").lower() or (c.organization_type_code or "") == "1" else 2,
                    "tax_regime_id": c.accounting_regime_id or "2",
                    "tax_level_id": c.fiscal_regime_id or "5",
                    "country_id": c.country_id or "45",
                    "department_id": c.department_id or "",
                    "city_id": c.city_id or "",
                }
            )

        past_invoices = (
            SalesInvoice.objects.filter(company=platform_company)
            .order_by("-created_at")[:200]
        )
        for inv in past_invoices:
            dni = "".join(ch for ch in str(inv.customer_dni or "") if ch.isdigit())
            if not dni or dni in seen_dnis:
                continue
            seen_dnis.add(dni)
            snap = inv.customer_snapshot or {}
            clients.append(
                {
                    "key": f"past:{dni}",
                    "source": "previous_invoice",
                    "company_name": inv.customer_name,
                    "dni": dni,
                    "verification_digit": str(snap.get("verification_digit") or ""),
                    "email": str(snap.get("email") or ""),
                    "mobile": str(snap.get("mobile") or ""),
                    "address": str(snap.get("address") or ""),
                    "identity_document_id": str(snap.get("identity_document_id") or ""),
                    "identity_document_code": str(snap.get("identity_document_code") or "NIT"),
                    "type_organization_id": int(snap.get("type_organization_id") or 1),
                    "tax_regime_id": str(snap.get("tax_regime_id") or "2"),
                    "tax_level_id": str(snap.get("tax_level_id") or "5"),
                    "country_id": str(snap.get("country_id") or "45"),
                    "department_id": str(snap.get("department_id") or ""),
                    "city_id": str(snap.get("city_id") or ""),
                }
            )

        # 2. Planes y combos activos (como si fueran productos para facturar rápido)
        plans: list[dict] = []
        for p in Plan.objects.filter(is_active=True).order_by("display_order", "name"):
            plans.append(
                {
                    "id": p.id,
                    "code": p.code,
                    "name": p.name,
                    "plan_type": p.plan_type,
                    "short_description": p.short_description or "",
                    "monthly_price": str(p.monthly_price) if p.monthly_price is not None else None,
                    "yearly_price": str(p.yearly_price) if p.yearly_price is not None else None,
                    "max_documents_per_month": p.max_documents_per_month,
                    "max_employees": p.max_employees,
                    "quote_only": bool(p.quote_only),
                }
            )

        bundles: list[dict] = []
        for b in (
            PlanBundle.objects.select_related("billing_plan", "payroll_plan")
            .filter(is_active=True)
            .order_by("display_order", "name")
        ):
            monthly = getattr(b, "monthly_price", None)
            yearly = getattr(b, "yearly_price", None)
            bundles.append(
                {
                    "id": b.id,
                    "slug": b.slug,
                    "name": b.name,
                    "short_description": b.short_description or "",
                    "billing_plan_name": b.billing_plan.name if b.billing_plan_id else "",
                    "payroll_plan_name": b.payroll_plan.name if b.payroll_plan_id else "",
                    "discount_percent": str(b.discount_percent or "0"),
                    "monthly_price": str(monthly) if monthly is not None else None,
                    "yearly_price": str(yearly) if yearly is not None else None,
                    "quote_only": bool(b.quote_only),
                }
            )

        try:
            catalogs = fetch_catalogs(env)
        except Exception:
            catalogs = {}

        return Response(
            {
                "environment": env,
                "issuer": serialize_platform_issuer(platform_company),
                "clients": clients,
                "plans": plans,
                "bundles": bundles,
                "catalogs": catalogs,
            }
        )
