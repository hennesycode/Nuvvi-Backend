from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import timedelta
from decimal import Decimal
from html import escape

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.audit.services import write_audit_log
from apps.companies.models import Company, CompanyProviderLink
from apps.companies.services import CompanyApplicationService, normalize_email, normalize_nit
from apps.dian.matias_service import get_connection
from apps.plans.models import Plan, PlanBundle
from apps.subscriptions.matias_quota_service import (
    compute_base_quota,
    ensure_invoicing_module_balance,
    sync_subscription_quota,
)
from apps.subscriptions.models import Subscription, SubscriptionHistory, SubscriptionPayment
from apps.subscriptions.services import add_billing_period
from apps.tenants.models import Tenant, TenantUser

from .models import CheckoutOrder, SubscriptionCertificateCharge

User = get_user_model()

DOC_TYPE_TO_USER_ID = {
    "CC": "cc",
    "CE": "ce",
    "NIT": "nit",
    "PP": "passport",
    "PASSPORT": "passport",
    "TI": "cc",
    "DIE": "ce",
}


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _format_cop(cents: int) -> str:
    amount = (cents or 0) // 100
    return f"${amount:,.0f}".replace(",", ".")


def _format_bogota_date(dt) -> str:
    if not dt:
        return "—"
    return timezone.localtime(dt).strftime("%d/%m/%Y")


def _format_bogota_datetime(dt) -> str:
    if not dt:
        return "—"
    return timezone.localtime(dt).strftime("%d/%m/%Y %I:%M %p")


def resolve_account_holder(order: CheckoutOrder) -> dict[str, str]:
    billing = order.billing_data or {}
    acct = order.account_data or {}
    same_as_billing = bool(acct.get("same_as_billing", True))

    if same_as_billing or not acct.get("email"):
        legal_name = str(billing.get("legal_name") or "").strip()
        parts = legal_name.split(" ", 1)
        first_name = str(acct.get("first_name") or (parts[0] if parts else "")).strip()
        last_name = str(acct.get("last_name") or (parts[1] if len(parts) > 1 else "")).strip()
        doc_type = str(billing.get("document_type") or "CC").upper()
        doc_number = "".join(ch for ch in str(billing.get("document_number") or "") if ch.isdigit())
        return {
            "first_name": first_name[:120],
            "last_name": last_name[:120],
            "full_name": (legal_name or f"{first_name} {last_name}".strip())[:255],
            "document_type": doc_type,
            "document_number": doc_number[:30],
            "email": str(billing.get("email") or "").strip().lower()[:255],
            "phone": "".join(ch for ch in str(billing.get("phone") or "") if ch.isdigit())[-10:],
            "department": str(billing.get("department") or "")[:120],
            "city": str(billing.get("city") or "")[:120],
            "address": str(billing.get("address") or "")[:255],
        }

    first_name = str(acct.get("first_name") or "").strip()
    last_name = str(acct.get("last_name") or "").strip()
    doc_type = str(acct.get("document_type") or "CC").upper()
    doc_number = "".join(ch for ch in str(acct.get("document_number") or "") if ch.isdigit())
    return {
        "first_name": first_name[:120],
        "last_name": last_name[:120],
        "full_name": f"{first_name} {last_name}".strip()[:255],
        "document_type": doc_type,
        "document_number": doc_number[:30],
        "email": str(acct.get("email") or "").strip().lower()[:255],
        "phone": "".join(ch for ch in str(acct.get("phone") or billing.get("phone") or "") if ch.isdigit())[-10:],
        "department": str(billing.get("department") or "")[:120],
        "city": str(billing.get("city") or "")[:120],
        "address": str(billing.get("address") or "")[:255],
    }


def _resolve_plan_and_bundle(order: CheckoutOrder) -> tuple[Plan | None, PlanBundle | None]:
    if order.offer_kind == "bundle":
        bundle = (
            PlanBundle.objects.select_related("billing_plan", "payroll_plan")
            .filter(pk=order.offer_id)
            .first()
        )
        if bundle:
            return bundle.billing_plan, bundle
        return None, None
    plan = Plan.objects.filter(pk=order.offer_id).first()
    return plan, None


def _norm_lookup(value: str | None) -> str:
    import unicodedata

    raw = unicodedata.normalize("NFKD", str(value or "").strip().lower())
    return " ".join("".join(ch for ch in raw if not unicodedata.combining(ch)).split())


def resolve_company_matias_catalog_fields(env: str, billing: dict) -> dict[str, str]:
    """Resuelve IDs reales de catálogos MATIAS para cliente (CC/NIT, persona natural/jurídica, país, depto, ciudad)."""
    doc_type = str(billing.get("document_type") or "").strip().upper()
    person_type = str(billing.get("person_type") or "").strip().lower()
    dept_name = str(billing.get("department") or "").strip()
    city_name = str(billing.get("city") or "").strip()

    resolved = {
        "identity_document_id": "",
        "identity_document_code": doc_type,
        "identity_document_name": "",
        "organization_type_id": "",
        "organization_type_code": "",
        "organization_type_name": (
            "Persona jurídica" if person_type == "juridica" else ("Persona natural" if person_type == "natural" else "")
        ),
        "country_id": "",
        "department_id": "",
        "city_id": "",
    }
    try:
        from apps.companies.serializers import fetch_catalogs

        catalogs = fetch_catalogs(env)
    except Exception as exc:
        logger.warning("Could not load MATIAS catalogs for checkout company env=%s error=%s", env, exc)
        return resolved

    # Tipo de documento (ej. CC -> code 13, NIT -> code 31)
    if doc_type:
        doc_code_map = {"NIT": "31", "CC": "13", "CE": "22", "TI": "12", "PP": "41", "DIE": "47"}
        expected_code = doc_code_map.get(doc_type, "")
        for row in catalogs.get("identity_documents") or []:
            abbr = str(row.get("abbreviation") or "").strip().upper()
            code = str(row.get("code") or "").strip()
            if (abbr and abbr == doc_type) or (expected_code and code == expected_code):
                resolved["identity_document_id"] = str(row.get("id") or "").strip()
                resolved["identity_document_name"] = str(
                    row.get("document_name") or row.get("name") or row.get("description") or ""
                ).strip()
                break

    # Tipo de organización (1 = Persona jurídica, 2 = Persona natural)
    if person_type in ("juridica", "natural"):
        target_code = "1" if person_type == "juridica" else "2"
        keyword = "juridic" if person_type == "juridica" else "natural"
        for row in catalogs.get("organization_types") or []:
            code = str(row.get("code") or row.get("id") or "").strip()
            label = _norm_lookup(row.get("type_organization") or row.get("name") or row.get("description") or "")
            if code == target_code or keyword in label:
                resolved["organization_type_id"] = str(row.get("id") or "").strip()
                resolved["organization_type_code"] = str(row.get("code") or target_code).strip()
                name = str(row.get("type_organization") or row.get("name") or row.get("description") or "").strip()
                if name:
                    resolved["organization_type_name"] = name
                break

    # País (Colombia)
    for row in catalogs.get("countries") or []:
        cname = _norm_lookup(row.get("country_name") or row.get("name") or "")
        abbr = str(row.get("abbreviation_A2") or row.get("code") or "").strip().upper()
        if cname == "colombia" or abbr == "CO":
            resolved["country_id"] = str(row.get("id") or "").strip()
            break

    # Departamento
    target_dept = _norm_lookup(dept_name)
    if target_dept:
        for row in catalogs.get("departments") or []:
            dname = _norm_lookup(row.get("name_department") or row.get("name") or row.get("label") or "")
            if dname and (dname == target_dept or target_dept in dname or dname in target_dept):
                resolved["department_id"] = str(row.get("id") or "").strip()
                break

    # Ciudad / municipio
    target_city = _norm_lookup(city_name)
    if target_city:
        exact_matches: list[dict] = []
        dept_matches: list[dict] = []
        for row in catalogs.get("cities") or []:
            cname = _norm_lookup(row.get("name_city") or row.get("name") or row.get("label") or "")
            if cname == target_city:
                exact_matches.append(row)
                if resolved["department_id"] and str(row.get("department_id") or "").strip() == resolved["department_id"]:
                    dept_matches.append(row)
        chosen = dept_matches[0] if dept_matches else (exact_matches[0] if len(exact_matches) == 1 else None)
        if chosen is None and exact_matches and not resolved["department_id"]:
            chosen = exact_matches[0]
        if chosen:
            resolved["city_id"] = str(chosen.get("id") or "").strip()
            if not resolved["department_id"] and chosen.get("department_id"):
                resolved["department_id"] = str(chosen.get("department_id")).strip()

    return resolved


def _ensure_tenant_and_company(order: CheckoutOrder, user: User, holder: dict[str, str]) -> tuple[Tenant, Company, bool]:
    billing = order.billing_data or {}
    nit = normalize_nit(billing.get("document_number") or holder["document_number"])
    billing_email = normalize_email(billing.get("email") or user.email)
    legal_name = str(billing.get("legal_name") or holder["full_name"] or user.full_name).strip()[:255]
    raw_phone = str(billing.get("phone") or holder["phone"] or "").strip()
    mobile_digits = "".join(ch for ch in raw_phone if ch.isdigit())[-10:]
    mobile_formatted = f"+57{mobile_digits}" if mobile_digits else ""
    env = str(getattr(settings, "DIAN_ENVIRONMENT", "sandbox") or "sandbox")
    if env not in ("sandbox", "production"):
        env = "sandbox"

    # 1. Tenant (Commercial Client visible in /admin/clientes & /admin/suscripciones)
    tenant = order.provisioned_tenant
    if tenant is None:
        if nit:
            tenant = Tenant.objects.filter(nit=nit).first()
        if tenant is None and billing_email:
            tenant = Tenant.objects.filter(email__iexact=billing_email).first()
        if tenant is None:
            tenant = Tenant.objects.create(
                name=legal_name,
                legal_name=legal_name,
                nit=nit,
                email=billing_email,
                phone=mobile_formatted,
                status=Tenant.Status.ACTIVE,
            )
        else:
            t_updates: list[str] = []
            if tenant.status != Tenant.Status.ACTIVE:
                tenant.status = Tenant.Status.ACTIVE
                t_updates.append("status")
            if legal_name and tenant.name != legal_name:
                tenant.name = legal_name
                t_updates.append("name")
            if legal_name and tenant.legal_name != legal_name:
                tenant.legal_name = legal_name
                t_updates.append("legal_name")
            if billing_email and tenant.email.lower() != billing_email.lower():
                tenant.email = billing_email
                t_updates.append("email")
            if mobile_formatted and tenant.phone != mobile_formatted:
                tenant.phone = mobile_formatted
                t_updates.append("phone")
            if nit and not tenant.nit:
                tenant.nit = nit
                t_updates.append("nit")
            if t_updates:
                t_updates.append("updated_at")
                tenant.save(update_fields=t_updates)

    # Link customer user as OWNER of this tenant
    TenantUser.objects.update_or_create(
        tenant=tenant,
        user=user,
        defaults={"role": TenantUser.Role.OWNER, "is_active": True},
    )

    # 2. Company record (scoped to environment) — includes archived records to avoid
    #    UniqueConstraint collisions on (environment, nit) and (environment, email).
    was_company_archived = False
    company = order.provisioned_company
    if company is None:
        base_qs = Company.objects.filter(environment=env, is_platform_issuer=False)
        if nit:
            company = base_qs.filter(nit=nit).order_by("archived_at").first()
        if company is None and billing_email:
            company = base_qs.filter(email__iexact=billing_email).order_by("archived_at").first()

        catalog_fields = resolve_company_matias_catalog_fields(env, billing)
        if company is None:
            company = Company.objects.create(
                tenant=tenant,
                environment=env,
                legal_name=legal_name,
                nit=nit or holder["document_number"],
                email=billing_email,
                owner_first_name=holder["first_name"] or legal_name[:120],
                owner_last_name=holder["last_name"],
                owner_user=user if (not user.is_staff and not user.is_superuser) else None,
                identity_document_id=catalog_fields["identity_document_id"],
                identity_document_code=catalog_fields["identity_document_code"] or "NIT",
                identity_document_name=catalog_fields["identity_document_name"],
                verification_digit=str(billing.get("verification_digit") or ""),
                organization_type_id=catalog_fields["organization_type_id"],
                organization_type_code=catalog_fields["organization_type_code"],
                organization_type_name=catalog_fields["organization_type_name"]
                or ("Persona jurídica" if billing.get("person_type") == "juridica" else "Persona natural"),
                fiscal_regime_name=str(billing.get("tax_regime") or ""),
                country_id=catalog_fields["country_id"],
                department_id=catalog_fields["department_id"],
                city_id=catalog_fields["city_id"],
                address=str(billing.get("address") or "")[:255],
                mobile=mobile_formatted,
                local_status=Company.LOCAL_ACTIVE,
                onboarding_status=Company.ONBOARDING_TAX_INFORMATION_PENDING,
            )
        else:
            was_company_archived = bool(company.archived_at or company.local_status == Company.LOCAL_ARCHIVED)
            # If another archived row holds the incoming email, release it to avoid unique collision.
            target_email = company.email
            if billing_email and billing_email.lower() != (company.email or "").lower():
                email_conflict = (
                    Company.objects.filter(environment=env, email__iexact=billing_email)
                    .exclude(pk=company.pk)
                    .first()
                )
                if email_conflict is None:
                    target_email = billing_email
                elif email_conflict.archived_at is not None and not email_conflict.is_platform_issuer:
                    freed_email = f"archived-{email_conflict.pk.hex[:8]}-{billing_email}"[:254]
                    email_conflict.email = freed_email
                    email_conflict.save(update_fields=["email", "updated_at"])
                    target_email = billing_email
                    write_audit_log(
                        action="checkout_archived_email_released",
                        entity="companies.Company",
                        entity_id=None,
                        status=AuditLog.STATUS_WARNING,
                        message="Se liberó correo de ficha archivada duplicada al reactivar cliente por pago Wompi.",
                        metadata={
                            "reference": order.reference,
                            "archived_company_id": str(email_conflict.pk),
                            "reactivated_company_id": str(company.pk),
                            "new_email_for_archived": freed_email,
                        },
                    )
                else:
                    logger.warning(
                        "Cannot update company email during checkout ref=%s because active company %s uses %s",
                        order.reference,
                        email_conflict.pk,
                        billing_email,
                    )

            company.tenant = tenant
            company.legal_name = legal_name
            company.email = target_email
            if nit and not company.nit:
                company.nit = nit
            company.owner_first_name = (holder["first_name"] or legal_name[:120])[:120]
            company.owner_last_name = holder["last_name"][:120]
            if not user.is_staff and not user.is_superuser:
                company.owner_user = user
            doc_type = catalog_fields["identity_document_code"] or str(billing.get("document_type") or "").strip().upper()
            if doc_type:
                company.identity_document_code = doc_type
            if catalog_fields["identity_document_id"]:
                company.identity_document_id = catalog_fields["identity_document_id"]
            if catalog_fields["identity_document_name"]:
                company.identity_document_name = catalog_fields["identity_document_name"]
            if billing.get("verification_digit") is not None:
                company.verification_digit = str(billing.get("verification_digit") or "")[:2]
            if catalog_fields["organization_type_id"]:
                company.organization_type_id = catalog_fields["organization_type_id"]
            if catalog_fields["organization_type_code"]:
                company.organization_type_code = catalog_fields["organization_type_code"]
            if catalog_fields["organization_type_name"]:
                company.organization_type_name = catalog_fields["organization_type_name"]
            elif billing.get("person_type"):
                company.organization_type_name = (
                    "Persona jurídica" if billing.get("person_type") == "juridica" else "Persona natural"
                )
            if catalog_fields["country_id"]:
                company.country_id = catalog_fields["country_id"]
            if catalog_fields["department_id"]:
                company.department_id = catalog_fields["department_id"]
            if catalog_fields["city_id"]:
                company.city_id = catalog_fields["city_id"]
            if billing.get("tax_regime"):
                company.fiscal_regime_name = str(billing.get("tax_regime") or "")[:160]
            if billing.get("address"):
                company.address = str(billing.get("address") or "")[:255]
            if mobile_formatted:
                company.mobile = mobile_formatted
            company.local_status = Company.LOCAL_ACTIVE
            company.archived_at = None
            if company.onboarding_status == Company.ONBOARDING_COMPANY_REGISTERED:
                company.onboarding_status = Company.ONBOARDING_TAX_INFORMATION_PENDING
            company.save()

            if was_company_archived:
                write_audit_log(
                    action="checkout_archived_company_reactivated",
                    entity="companies.Company",
                    entity_id=None,
                    status=AuditLog.STATUS_SUCCESS,
                    message=f"Cliente archivado reactivado y actualizado tras pago Wompi ({order.reference}).",
                    metadata={
                        "reference": order.reference,
                        "company_id": str(company.pk),
                        "nit": company.nit,
                        "email": company.email,
                        "legal_name": company.legal_name,
                    },
                )

    CompanyProviderLink.objects.get_or_create(
        company=company,
        provider=CompanyProviderLink.PROVIDER_MATIAS,
        environment=company.environment,
        defaults={"provider_status": CompanyProviderLink.STATUS_PENDING_CREATION},
    )
    return tenant, company, was_company_archived


logger = logging.getLogger(__name__)


def _extract_order_pricing(order: CheckoutOrder) -> dict:
    snapshot = order.wompi_response_snapshot if isinstance(order.wompi_response_snapshot, dict) else {}
    pricing = snapshot.get("pricing") if isinstance(snapshot.get("pricing"), dict) else {}
    plan_cents = int(pricing.get("plan_amount_in_cents") or order.amount_in_cents or 0)
    cert_cents = int(pricing.get("certificate_amount_in_cents") or 0)
    if plan_cents + cert_cents != int(order.amount_in_cents or 0) or plan_cents <= 0:
        plan_cents = int(order.amount_in_cents or 0)
        cert_cents = 0
    return {
        "plan_amount_in_cents": plan_cents,
        "certificate_amount_in_cents": cert_cents,
        "certificate_included": bool(pricing.get("certificate_included", False)),
        "total_amount_in_cents": int(order.amount_in_cents or 0),
    }


def _send_transactional_email(*, to_email: str, subject: str, text_message: str, html_message: str) -> str:
    """Usa Brevo API cuando está configurada en producción; cae a Django send_mail en dev/tests."""
    provider_name = str(getattr(settings, "EMAIL_DELIVERY_PROVIDER", "brevo") or "brevo").strip().lower()
    brevo_key = str(getattr(settings, "BREVO_API_KEY", "") or "").strip()
    from_email = str(
        getattr(settings, "EMAIL_FROM_ADDRESS", "") or getattr(settings, "DEFAULT_FROM_EMAIL", "") or "no-reply@nuvvi.cloud"
    ).strip()
    from_name = str(getattr(settings, "EMAIL_FROM_NAME", "") or "NUVVI").strip()
    reply_to = str(getattr(settings, "EMAIL_REPLY_TO", "") or "").strip()

    if provider_name == "brevo" and brevo_key:
        from apps.invoicing.email_providers import EmailMessagePayload, get_email_provider

        provider = get_email_provider()
        return provider.send(
            EmailMessagePayload(
                to=[to_email],
                subject=subject,
                html_body=html_message,
                text_body=text_message,
                from_email=from_email,
                from_name=from_name,
                reply_to=reply_to,
            )
        )

    send_mail(
        subject,
        text_message,
        settings.DEFAULT_FROM_EMAIL,
        [to_email],
        html_message=html_message,
        fail_silently=False,
    )
    return "django-mail-sent"


def _generate_temp_password(length: int = 12) -> str:
    """Genera una contraseña temporal fuerte sin caracteres ambiguos (0/O/1/l/I)."""
    uppers = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    lowers = "abcdefghijkmnpqrstuvwxyz"
    digits = "23456789"
    symbols = "*#@!+"
    alphabet = uppers + lowers + digits
    chars = [
        secrets.choice(uppers),
        secrets.choice(lowers),
        secrets.choice(digits),
        secrets.choice(symbols),
        *[secrets.choice(alphabet) for _ in range(max(4, length - 4))],
    ]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def _ensure_active_subscription(
    order: CheckoutOrder, tenant: Tenant, company: Company
) -> Subscription | None:
    if order.provisioned_subscription_id and order.provisioned_subscription:
        return order.provisioned_subscription

    plan, bundle = _resolve_plan_and_bundle(order)
    if not plan:
        return None

    paid_at = order.paid_at or timezone.now()
    cycle = (
        Subscription.BillingCycle.YEARLY
        if order.billing_cycle == "yearly"
        else Subscription.BillingCycle.MONTHLY
    )
    period_end = add_billing_period(paid_at, cycle, anchor_day=paid_at.day)
    paid_amount = (Decimal(order.amount_in_cents) / Decimal("100")).quantize(Decimal("0.01"))
    pricing = _extract_order_pricing(order)
    plan_amount = (Decimal(pricing["plan_amount_in_cents"]) / Decimal("100")).quantize(Decimal("0.01"))
    cert_amount = (Decimal(pricing["certificate_amount_in_cents"]) / Decimal("100")).quantize(Decimal("0.01"))

    subscription = Subscription(
        tenant=tenant,
        plan=plan,
        bundle=bundle,
        status=Subscription.Status.ACTIVE,
        billing_cycle=cycle,
        current_period_start=paid_at,
        current_period_end=period_end,
        billing_anchor_day=paid_at.day,
        currency=order.currency or "COP",
        auto_renew=False,
    )
    # Snapshot del precio recurrente del plan (sin incluir el certificado anual de pago único).
    from apps.subscriptions.services import resolve_catalog_base_price

    catalog_price = resolve_catalog_base_price(subscription, plan=plan, bundle=bundle, cycle=cycle)
    if catalog_price is not None and catalog_price == plan_amount:
        subscription.snapshot_current_plan()
    else:
        subscription.snapshot_current_plan(agreed_price=plan_amount)
    subscription.save()

    # Record verified external Wompi payment (passes SubscriptionPayment.clean())
    SubscriptionPayment.objects.create(
        subscription=subscription,
        period_start=paid_at,
        period_end=period_end,
        payment_kind="initial",
        plan_name_snapshot=order.offer_name,
        amount=paid_amount,
        currency=order.currency or "COP",
        payment_method=order.selected_method_key or order.wompi_payment_type or "wompi",
        status=SubscriptionPayment.Status.CONFIRMED,
        provider="wompi",
        provider_reference=order.reference,
        external_evidence={
            "source": "wompi",
            "order_reference": order.reference,
            "wompi_transaction_id": order.wompi_transaction_id,
            "wompi_status": "APPROVED",
            "payment_method_type": order.wompi_payment_type,
            "plan_amount": str(plan_amount),
            "certificate_amount": str(cert_amount),
            "certificate_included_annual": pricing["certificate_included"],
        },
        externally_verified_at=paid_at,
        paid_at=paid_at,
    )

    SubscriptionHistory.objects.create(
        subscription=subscription,
        actor=None,
        action="wompi_payment_activated",
        from_status="pending",
        to_status=Subscription.Status.ACTIVE,
        details={
            "order_reference": order.reference,
            "wompi_transaction_id": order.wompi_transaction_id,
            "amount": str(paid_amount),
            "plan_amount": str(plan_amount),
            "certificate_amount": str(cert_amount),
            "currency": order.currency or "COP",
            "period_start": paid_at.isoformat(),
            "period_end": period_end.isoformat(),
        },
    )

    # Enable local invoicing module balance immediately
    ensure_invoicing_module_balance(subscription, company=company)

    # Record paid annual digital certificate charge separately (1-year validity while monthly plan renews next month)
    if cert_amount > 0:
        cert_nit = normalize_nit((order.billing_data or {}).get("document_number") or tenant.nit or company.nit)
        SubscriptionCertificateCharge.objects.get_or_create(
            tenant=tenant,
            period_start=paid_at,
            defaults={
                "nit_snapshot": cert_nit or tenant.nit,
                "amount_cop": int(cert_amount),
                "billing_cycle": "monthly",
                "status": SubscriptionCertificateCharge.Status.PAID,
            },
        )
    return subscription


def _sync_company_and_quota_with_matias(company: Company, subscription: Subscription, order: CheckoutOrder) -> None:
    """
    Fail-safe MATIAS sync reusing Nuvvi's official CompanyService and matias_quota_service.
    Never invents MATIAS/DIAN catalog IDs; never rolls back an already-paid subscription.
    """
    try:
        connection = get_connection(company.environment)
        if not connection.enabled:
            subscription.matias_sync_status = "not_synced"
            subscription.matias_sync_error = (
                f"Conexión MATIAS ({company.environment}) deshabilitada; pendiente de sincronización."
            )
            subscription.save(update_fields=["matias_sync_status", "matias_sync_error", "updated_at"])
            return

        # 1. Try idempotent lookup/sync by NIT or email in MATIAS
        service = CompanyApplicationService(environment=company.environment, user=None, request=None)
        try:
            service.sync_company(company)
            link = company.provider_links.filter(
                provider=CompanyProviderLink.PROVIDER_MATIAS,
                environment=company.environment,
            ).first()
            if link and link.matias_client_uuid:
                import json as _json
                from apps.companies.services import _build_customer_update_records, response_success

                if not link.enabled_in_provider:
                    enable_res = service.client.enable_company(client_uuid=link.matias_client_uuid)
                    enable_ok = bool(enable_res.get("ok") and response_success(enable_res.get("data")))
                    service.record_attempt(
                        company=company,
                        operation="ENABLE",
                        response=enable_res,
                        method="POST",
                        successful=enable_ok,
                    )
                    if not enable_ok:
                        write_audit_log(
                            action="checkout_matias_enable_warning",
                            entity="companies.Company",
                            entity_id=None,
                            status=AuditLog.STATUS_WARNING,
                            message="MATIAS no permitió habilitar el cliente archivado.",
                            error_message=str(enable_res.get("error") or "")[:300],
                            metadata={"reference": order.reference, "company_id": str(company.id)},
                        )

                # Push updated fiscal/contact fields (identity_document_id, type_organization_id, city_id, etc.)
                # and verify response from MATIAS.
                records = _build_customer_update_records(company, {})
                snapshot = link.last_remote_snapshot if isinstance(link.last_remote_snapshot, dict) else {}
                remote_mismatch = any(
                    str(snapshot.get(k) or "") != str(records.get(k) or "")
                    for k in ("identity_document_id", "type_organization_id", "company_name", "email", "address")
                    if k in records and records.get(k) not in (None, "")
                )
                if not link.enabled_in_provider or remote_mismatch:
                    update_res = service.client.update_company(
                        client_uuid=link.matias_client_uuid,
                        payload={"records": _json.dumps(records, separators=(",", ":"))},
                    )
                    update_ok = bool(update_res.get("ok") and response_success(update_res.get("data")))
                    service.record_attempt(
                        company=company,
                        operation="UPDATE",
                        response=update_res,
                        method="PUT",
                        successful=update_ok,
                    )
                    write_audit_log(
                        action="checkout_matias_company_updated" if update_ok else "checkout_matias_company_update_warning",
                        entity="companies.Company",
                        entity_id=None,
                        status=AuditLog.STATUS_SUCCESS if update_ok else AuditLog.STATUS_WARNING,
                        message=(
                            "Datos fiscales del cliente actualizados y verificados en MATIAS."
                            if update_ok
                            else "MATIAS rechazó la actualización fiscal del cliente tras el pago."
                        ),
                        error_message="" if update_ok else str(update_res.get("error") or "")[:300],
                        metadata={
                            "reference": order.reference,
                            "company_id": str(company.id),
                            "identity_document_id": records.get("identity_document_id"),
                            "type_organization_id": records.get("type_organization_id"),
                        },
                    )
                    service.sync_company(company)
        except Exception as exc:
            write_audit_log(
                action="checkout_matias_company_sync_warning",
                entity="companies.Company",
                entity_id=None,
                status=AuditLog.STATUS_WARNING,
                message="No se pudo sincronizar automáticamente la empresa con MATIAS tras el pago.",
                error_message=str(exc),
                metadata={"reference": order.reference, "company_id": str(company.id), "environment": company.environment},
            )

        # 2. If the company is linked & registered in MATIAS, assign document quota immediately
        sync_result = sync_subscription_quota(subscription, actor=None, strict=False)
        ensure_invoicing_module_balance(subscription, company=company)
        write_audit_log(
            action="checkout_matias_quota_synced" if (sync_result or {}).get("synced") else "checkout_matias_quota_pending",
            entity="subscriptions.Subscription",
            entity_id=subscription.id,
            status=AuditLog.STATUS_SUCCESS if (sync_result or {}).get("synced") else AuditLog.STATUS_WARNING,
            message="Sincronización automática de cuota MATIAS tras pago Wompi.",
            metadata={"reference": order.reference, "result": sync_result},
        )
    except ValidationError as exc:
        subscription.matias_sync_status = "error"
        subscription.matias_sync_error = str(exc)[:500]
        subscription.save(update_fields=["matias_sync_status", "matias_sync_error", "updated_at"])
    except Exception as exc:
        subscription.matias_sync_status = "error"
        subscription.matias_sync_error = str(exc)[:500]
        subscription.save(update_fields=["matias_sync_status", "matias_sync_error", "updated_at"])


def _send_plan_activated_email(
    order: CheckoutOrder,
    user: User,
    subscription: Subscription | None,
    temp_password: str | None,
) -> str:
    base_url = str(settings.FRONTEND_BASE_URL or "http://localhost:8002").rstrip("/")
    billing_email = str((order.billing_data or {}).get("email") or user.email)
    username = user.username or user.identification_number or user.email
    cycle_label = "Anual" if order.billing_cycle == "yearly" else "Mensual"
    pricing = _extract_order_pricing(order)
    plan_label = _format_cop(pricing["plan_amount_in_cents"])
    cert_cents = pricing["certificate_amount_in_cents"]
    cert_label = _format_cop(cert_cents) if cert_cents > 0 else ("Incluido" if pricing["certificate_included"] else "")
    paid_label = _format_cop(order.amount_in_cents)
    paid_at_dt = order.paid_at or timezone.now()
    paid_at_label = _format_bogota_datetime(paid_at_dt)
    next_payment_label = (
        _format_bogota_date(subscription.current_period_end) if subscription else "Por confirmar"
    )
    cert_valid_until_label = _format_bogota_date(add_billing_period(paid_at_dt, "yearly", anchor_day=paid_at_dt.day))
    cert_text_line = (
        f"- Certificado digital anual: {cert_label}{' COP' if cert_cents > 0 else ''} (vigente hasta {cert_valid_until_label})\n"
        if cert_label
        else ""
    )
    cert_html_row = (
        f"""<tr>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;">Certificado digital anual<br/><span style="font-size:11px;color:#6C8398;">Vigente hasta {cert_valid_until_label}</span></td>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;text-align:right;font-weight:700;color:{'#102F4B' if cert_cents > 0 else '#178C68'};">{escape(cert_label)}{' COP' if cert_cents > 0 else ''}</td>
                </tr>"""
        if cert_label
        else ""
    )
    docs_quota = compute_base_quota(subscription) if subscription else 0
    docs_label = f"{docs_quota:,} documentos incluidos".replace(",", ".") if docs_quota > 0 else "Según plan contratado"

    cta_url = f"{base_url}/login"
    cta_label = "Iniciar sesión en Nuvvi"
    if temp_password:
        temp_pwd_text = f"- Contraseña temporal: {temp_password}\n"
        temp_pwd_html = (
            f'<p style="margin:0 0 8px;font-size:14px;color:#102F4B;">'
            f'<strong>Contraseña temporal:</strong> '
            f'<code style="background:#ffffff;border:1px solid #BFDDFB;border-radius:8px;padding:3px 8px;font-size:14px;font-weight:700;color:#246FC1;">{escape(temp_password)}</code>'
            f"</p>"
        )
        access_note = (
            "Al iniciar sesión por primera vez con esta contraseña temporal, Nuvvi te pedirá "
            "crear tu contraseña personal y luego iniciar sesión nuevamente. "
            "Tu usuario siempre será tu número de documento."
        )
    else:
        temp_pwd_text = ""
        temp_pwd_html = ""
        access_note = (
            "Tu cuenta ya existe en Nuvvi. Puedes ingresar inmediatamente con tu usuario (número de documento) y tu contraseña actual."
        )

    include_einvoice_notice = subscription is None or bool(subscription.requires_electronic_invoice)
    einvoice_text = (
        f"\n\nFACTURA ELECTRÓNICA\n"
        f"Tu factura electrónica del pago se enviará directamente a {billing_email}.\n"
        if include_einvoice_notice
        else "\n"
    )
    einvoice_html = (
        f"""<div style="background:#EBFBF5;border:1px solid #A7E6D1;border-radius:14px;padding:14px 16px;margin:0 0 18px;">
              <p style="margin:0;font-size:13px;color:#145943;"><strong>Factura electrónica DIAN:</strong> Tu factura del pago se enviará directamente a <strong>{escape(billing_email)}</strong>.</p>
            </div>"""
        if include_einvoice_notice
        else ""
    )

    subject = f"¡Gracias por suscribirte a Nuvvi! Tu cuenta {order.offer_name} está activa"
    text_message = (
        f"Hola {user.full_name},\n\n"
        f"¡Gracias por suscribirte a Nuvvi! Confirmamos tu pago y ya activamos tu cuenta y tu plan {order.offer_name} ({cycle_label}).\n\n"
        f"DETALLE DE TU PAGO Y PLAN\n"
        f"- Plan: {order.offer_name} ({cycle_label}) — {plan_label} COP\n"
        f"{cert_text_line}"
        f"- Estado: Pagado y activo\n"
        f"- Capacidad: {docs_label}\n"
        f"- Total pagado hoy: {paid_label} COP\n"
        f"- Referencia: {order.reference}\n"
        f"- Fecha de activación: {paid_at_label}\n"
        f"- Próxima fecha de pago ({cycle_label}): {next_payment_label} ({plan_label} COP)\n\n"
        f"DATOS DE ACCESO\n"
        f"- Usuario (número de documento): {username}\n"
        f"{temp_pwd_text}"
        f"- Correo: {user.email}\n"
        f"- {access_note}\n"
        f"- {cta_label}: {cta_url}"
        f"{einvoice_text}"
    )
    html_message = f"""
    <div style="margin:0;padding:0;background:#F4F9FF;font-family:Arial,Helvetica,sans-serif;color:#102F4B;">
      <div style="max-width:650px;margin:0 auto;padding:32px 16px;">
        <div style="background:#ffffff;border:1px solid #D9ECFA;border-radius:28px;overflow:hidden;box-shadow:0 20px 50px rgba(36,111,193,.15);">
          <div style="background:linear-gradient(135deg,#0C1E33,#1D5FA8,#246FC1);padding:34px 30px;text-align:center;color:#fff;">
            <img src="{base_url}/logo-favicon-nuvvi.png" alt="Nuvvi" style="width:66px;height:66px;object-fit:contain;margin-bottom:12px;" />
            <div style="display:inline-block;background:rgba(23,140,104,.28);border:1px solid rgba(167,230,209,.55);color:#D8F5EB;font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;padding:5px 14px;border-radius:999px;margin-bottom:10px;">Pago confirmado · Cuenta activa</div>
            <h1 style="margin:0;font-size:25px;letter-spacing:-.01em;">¡Gracias por suscribirte a Nuvvi!</h1>
            <p style="margin:8px 0 0;color:#D9ECFA;font-size:14px;">{escape(order.offer_name)} · Facturación {cycle_label}</p>
          </div>

          <div style="padding:30px;">
            <p style="font-size:16px;margin:0 0 10px;">Hola <strong>{escape(user.full_name)}</strong>,</p>
            <p style="font-size:14px;line-height:1.65;color:#39566F;margin:0 0 22px;">
              ¡Qué alegría tenerte con nosotros! Confirmamos tu pago correctamente, creamos tu cuenta de cliente, activamos tu suscripción y ya puedes ingresar a tu panel de Nuvvi.
            </p>

            <div style="background:#F8FCFF;border:1px solid #D9ECFA;border-radius:18px;padding:20px;margin:0 0 18px;">
              <p style="margin:0 0 12px;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.08em;color:#246FC1;">Detalle de tu pago y suscripción</p>
              <table style="width:100%;border-collapse:collapse;font-size:13px;color:#39566F;">
                <tr>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;">Plan / Combo</td>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;text-align:right;font-weight:700;color:#102F4B;">{escape(order.offer_name)} ({cycle_label})</td>
                </tr>
                <tr>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;">Estado</td>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;text-align:right;font-weight:700;color:#178C68;">Pagado y activo</td>
                </tr>
                <tr>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;">Capacidad incluida</td>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;text-align:right;font-weight:700;color:#102F4B;">{escape(docs_label)}</td>
                </tr>
                <tr>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;">Suscripción ({cycle_label})</td>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;text-align:right;font-weight:700;color:#102F4B;">{escape(plan_label)} COP</td>
                </tr>
                {cert_html_row}
                <tr>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;">Total pagado hoy</td>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;text-align:right;font-weight:800;color:#246FC1;">{escape(paid_label)} COP</td>
                </tr>
                <tr>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;">Referencia</td>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;text-align:right;font-family:monospace;color:#102F4B;">{escape(order.reference)}</td>
                </tr>
                <tr>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;">Fecha de activación</td>
                  <td style="padding:6px 0;border-bottom:1px solid #EEF6FC;text-align:right;color:#102F4B;">{paid_at_label}</td>
                </tr>
                <tr>
                  <td style="padding:8px 0 0;font-weight:700;color:#102F4B;">Próximo cobro ({cycle_label})</td>
                  <td style="padding:8px 0 0;text-align:right;font-weight:800;color:#246FC1;font-size:14px;">{next_payment_label} · {escape(plan_label)} COP</td>
                </tr>
              </table>
            </div>

            <div style="background:#EDF8FF;border:1px solid #BFDDFB;border-radius:18px;padding:18px;margin:0 0 18px;">
              <p style="margin:0 0 8px;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.08em;color:#246FC1;">Tus datos de acceso</p>
              <p style="margin:0 0 6px;font-size:14px;color:#102F4B;"><strong>Usuario:</strong> {escape(username)}</p>
              {temp_pwd_html}
              <p style="margin:0 0 8px;font-size:14px;color:#102F4B;"><strong>Correo:</strong> {escape(user.email)}</p>
              <p style="margin:0;font-size:12px;line-height:1.55;color:#39566F;">{escape(access_note)}</p>
            </div>

            <div style="text-align:center;margin:26px 0;">
              <a href="{cta_url}" style="display:inline-block;background:#246FC1;color:#fff;text-decoration:none;font-weight:700;font-size:15px;padding:14px 30px;border-radius:14px;box-shadow:0 10px 26px rgba(36,111,193,.28);">{cta_label}</a>
            </div>

            {einvoice_html}

            <p style="font-size:11px;line-height:1.55;color:#6C8398;margin:0;">
              Gracias por confiar en Nuvvi. Si necesitas acompañamiento con tu habilitación DIAN, responde a este correo o contáctanos desde tu panel.
            </p>
          </div>
        </div>
      </div>
    </div>
    """
    return _send_transactional_email(
        to_email=user.email,
        subject=subject,
        text_message=text_message,
        html_message=html_message,
    )


def provision_customer_account_for_order(order_id) -> CheckoutOrder | None:
    """
    Idempotently executes the full post-payment activation pipeline on APPROVED:
    1. Creates/links Customer User (username = document_number)
    2. Creates/links Tenant (client) + TenantUser(OWNER) + Company
    3. Creates & activates Subscription + verified SubscriptionPayment (visible in /admin/suscripciones)
    4. Attempts fail-safe MATIAS sync & quota assignment
    5. Sends branded HTML email with plan details, next billing date, username, and /crear-contrasena/:token link
    """
    token_to_send: str | None = None
    subscription: Subscription | None = None
    company: Company | None = None
    user: User | None = None

    with transaction.atomic():
        order = CheckoutOrder.objects.select_for_update().filter(pk=order_id).first()
        if not order or order.status != CheckoutOrder.Status.APPROVED:
            return order
        if (
            order.provisioned_user_id
            and order.provisioned_subscription_id
            and order.welcome_email_sent_at
        ):
            return order

        holder = resolve_account_holder(order)
        email = holder["email"]
        if not email:
            return order

        doc_num = holder["document_number"]
        id_type = DOC_TYPE_TO_USER_ID.get(holder["document_type"], "cc")

        user = order.provisioned_user
        was_user_inactive = False
        if user is None:
            existing_user = User.objects.filter(email__iexact=email).first()
            if existing_user is None and doc_num:
                existing_user = User.objects.filter(
                    identification_number=doc_num,
                    is_staff=False,
                    is_superuser=False,
                ).first()
            if existing_user:
                user = existing_user
                was_user_inactive = not user.is_active
                if not user.is_staff and not user.is_superuser:
                    u_updates: list[str] = []
                    if not user.is_active:
                        user.is_active = True
                        u_updates.append("is_active")
                    if holder["full_name"] and user.full_name != holder["full_name"]:
                        user.full_name = holder["full_name"]
                        u_updates.append("full_name")
                    if holder["first_name"] and user.first_name != holder["first_name"]:
                        user.first_name = holder["first_name"]
                        u_updates.append("first_name")
                    if holder["last_name"] and user.last_name != holder["last_name"]:
                        user.last_name = holder["last_name"]
                        u_updates.append("last_name")
                    if doc_num and user.identification_number != doc_num:
                        user.identification_number = doc_num
                        u_updates.append("identification_number")
                    if id_type and user.identification_type != id_type:
                        user.identification_type = id_type
                        u_updates.append("identification_type")
                    if holder["department"] and user.department != holder["department"]:
                        user.department = holder["department"]
                        u_updates.append("department")
                    if holder["city"] and user.city != holder["city"]:
                        user.city = holder["city"]
                        u_updates.append("city")
                    if holder["address"] and user.address != holder["address"]:
                        user.address = holder["address"]
                        u_updates.append("address")
                    if holder["phone"] and user.phone_number != holder["phone"]:
                        user.phone_number = holder["phone"]
                        u_updates.append("phone_number")
                    if doc_num and (not user.username or user.username != doc_num):
                        if not User.objects.filter(username__iexact=doc_num).exclude(pk=user.pk).exists():
                            user.username = doc_num
                            u_updates.append("username")
                    if email and user.email.lower() != email.lower():
                        if not User.objects.filter(email__iexact=email).exclude(pk=user.pk).exists():
                            user.email = email
                            u_updates.append("email")
                    if u_updates:
                        u_updates.append("updated_at")
                        user.save(update_fields=u_updates)
            else:
                base_username = doc_num or email.split("@")[0][:40]
                username = base_username
                suffix = 1
                while User.objects.filter(username__iexact=username).exists():
                    suffix += 1
                    username = f"{base_username}-{suffix}"

                user = User(
                    email=email,
                    username=username,
                    full_name=holder["full_name"] or username,
                    first_name=holder["first_name"],
                    last_name=holder["last_name"],
                    admin_role=User.ROLE_COMPANY,
                    identification_type=id_type,
                    identification_number=doc_num,
                    department=holder["department"],
                    city=holder["city"],
                    address=holder["address"],
                    phone_country_code="+57",
                    phone_number=holder["phone"],
                    is_staff=False,
                    is_active=True,
                )
                user.set_unusable_password()
                user.save()

            order.provisioned_user = user
            order.provisioned_at = order.provisioned_at or timezone.now()
            order.save(update_fields=["provisioned_user", "provisioned_at", "updated_at"])

        # Create/link/reactivate Tenant & Company (handles archived records without UniqueConstraint crash)
        tenant, company, was_company_archived = _ensure_tenant_and_company(order, user, holder)
        order.provisioned_tenant = tenant
        order.provisioned_company = company

        # Create & activate Subscription with confirmed Wompi payment
        subscription = _ensure_active_subscription(order, tenant, company)
        order.provisioned_subscription = subscription
        order.save(
            update_fields=[
                "provisioned_tenant",
                "provisioned_company",
                "provisioned_subscription",
                "updated_at",
            ]
        )

        # Generate strong temporary password for new or reactivated non-staff users (forces change on first login)
        should_issue_temp_password = (
            not user.is_staff
            and not user.is_superuser
            and not order.welcome_email_sent_at
            and (not user.has_usable_password() or was_user_inactive or was_company_archived)
        )
        if should_issue_temp_password:
            temp_password = _generate_temp_password()
            user.set_password(temp_password)
            user.must_change_password = True
            user.invitation_sent_at = timezone.now()
            user.save(
                update_fields=[
                    "password",
                    "must_change_password",
                    "invitation_sent_at",
                    "updated_at",
                ]
            )
            token_to_send = temp_password

    # Auto-convert any matching open Lead(s) in /admin/prospectos
    try:
        from apps.leads.services import mark_matching_leads_converted

        billing_data = order.billing_data or {}
        acct_data = order.account_data or {}
        mark_matching_leads_converted(
            lead_id=order.lead_id,
            emails=[
                str(billing_data.get("email") or ""),
                str(acct_data.get("email") or ""),
                user.email if user else "",
            ],
            document_numbers=[
                str(billing_data.get("document_number") or ""),
                str(acct_data.get("document_number") or ""),
                user.identification_number if user else "",
            ],
            phones=[
                str(billing_data.get("phone") or ""),
                str(acct_data.get("phone") or ""),
                user.phone_number if user else "",
            ],
            reason=f"Convertido automáticamente por pago Wompi aprobado ({order.reference} · {order.offer_name}).",
            metadata={
                "source": "wompi_approved",
                "order_reference": order.reference,
                "wompi_transaction_id": order.wompi_transaction_id,
                "subscription_id": subscription.id if subscription else None,
            },
        )
    except Exception as exc:
        logger.warning(
            "Could not auto-convert lead for checkout order ref=%s error=%s",
            order.reference,
            exc,
        )

    # External side-effects outside DB lock (fail-safe)
    if company is not None and subscription is not None:
        _sync_company_and_quota_with_matias(company, subscription, order)

    # Create Nuvvi's own Casa de Software electronic invoice (fail-closed if MATIAS emission disabled)
    try:
        from apps.invoicing.platform_issuer import create_subscription_invoice_for_order

        create_subscription_invoice_for_order(order, auto_emit=True, actor=None)
    except Exception as exc:
        write_audit_log(
            action="checkout_platform_invoice_failed",
            entity="billing.CheckoutOrder",
            entity_id=None,
            status=AuditLog.STATUS_WARNING,
            message=f"No se pudo crear automáticamente la factura propia para {order.reference}.",
            error_message=str(exc)[:300],
            metadata={"reference": order.reference},
        )

    if user is not None and not order.welcome_email_sent_at:
        try:
            delivery_ref = _send_plan_activated_email(order, user, subscription, token_to_send)
            order.welcome_email_sent_at = timezone.now()
            order.save(update_fields=["welcome_email_sent_at", "updated_at"])
            logger.info(
                "Checkout welcome email sent ref=%s email=%s delivery_ref=%s",
                order.reference,
                user.email,
                delivery_ref,
            )
            write_audit_log(
                action="checkout_plan_activated_email_sent",
                entity="billing.CheckoutOrder",
                entity_id=None,
                status=AuditLog.STATUS_SUCCESS,
                message=f"Correo de plan activado enviado ({order.reference}).",
                metadata={
                    "reference": order.reference,
                    "email": user.email,
                    "username": user.username,
                    "delivery_ref": delivery_ref,
                    "subscription_id": subscription.id if subscription else None,
                },
            )
        except Exception as exc:
            logger.error(
                "Checkout welcome email FAILED ref=%s email=%s error=%s",
                order.reference,
                user.email,
                exc,
            )
            write_audit_log(
                action="checkout_plan_activated_email_failed",
                entity="billing.CheckoutOrder",
                entity_id=None,
                status=AuditLog.STATUS_ERROR,
                message=f"No se pudo enviar correo de plan activado ({order.reference}).",
                error_message=str(exc),
                metadata={"reference": order.reference, "email": user.email},
            )
    return order
