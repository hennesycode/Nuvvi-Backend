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
        "accounting_regime_id": "",
        "accounting_regime_code": "",
        "accounting_regime_name": "",
        "fiscal_regime_id": "",
        "fiscal_regime_code": "",
        "fiscal_regime_name": "",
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

    # Régimen contable / tributario (tax_regime_id -> accounting_regimes: 48=IVA, 49=No responsable de IVA)
    tax_regime = _norm_lookup(billing.get("tax_regime") or "")
    fiscal_code_hint = str(billing.get("fiscal_responsibilities") or "").strip().upper()
    accounting_rows = catalogs.get("accounting_regimes") or []
    if accounting_rows:
        target_acc_codes: tuple[str, ...] = ()
        if tax_regime == "no_responsable_iva" or fiscal_code_hint == "R-99-PN":
            target_acc_codes = ("49",)
            acc_keywords = ("no responsable",)
        elif tax_regime == "regimen_simple" or fiscal_code_hint == "O-47":
            target_acc_codes = ("47", "48")
            acc_keywords = ("simple", "no responsable")
        elif tax_regime in ("responsable_iva", "gran_contribuyente") or fiscal_code_hint in ("48", "O-13", "O-48"):
            target_acc_codes = ("48",)
            acc_keywords = ("iva", "responsable")
        else:
            target_acc_codes = ("49", "48")
            acc_keywords = ("no responsable", "iva")

        chosen_acc = None
        for code_opt in target_acc_codes:
            for row in accounting_rows:
                rcode = str(row.get("code") or "").strip()
                if rcode == code_opt:
                    chosen_acc = row
                    break
            if chosen_acc:
                break
        if chosen_acc is None:
            for kw in acc_keywords:
                for row in accounting_rows:
                    label = _norm_lookup(row.get("name") or row.get("regime_name") or row.get("description") or "")
                    if kw in label and (kw != "iva" or "no responsable" not in label):
                        chosen_acc = row
                        break
                if chosen_acc:
                    break
        if chosen_acc is None and tax_regime == "no_responsable_iva":
            for row in accounting_rows:
                label = _norm_lookup(row.get("name") or row.get("regime_name") or row.get("description") or "")
                if "no " in label:
                    chosen_acc = row
                    break
        if chosen_acc:
            resolved["accounting_regime_id"] = str(chosen_acc.get("id") or "").strip()
            resolved["accounting_regime_code"] = str(chosen_acc.get("code") or "").strip()
            resolved["accounting_regime_name"] = str(
                chosen_acc.get("name") or chosen_acc.get("regime_name") or chosen_acc.get("description") or ""
            ).strip()

    # Nivel / responsabilidad fiscal (tax_level_id -> fiscal_regimes: R-99-PN, O-47, O-13, O-15, O-23)
    fiscal_rows = catalogs.get("fiscal_regimes") or []
    if fiscal_rows:
        target_fiscal_codes: list[str] = []
        if fiscal_code_hint:
            target_fiscal_codes.append(fiscal_code_hint)
        if tax_regime == "gran_contribuyente":
            target_fiscal_codes.extend(["O-13", "R-99-PN"])
        elif tax_regime == "regimen_simple":
            target_fiscal_codes.extend(["O-47", "R-99-PN"])
        elif tax_regime == "responsable_iva":
            target_fiscal_codes.extend(["O-48", "O-13", "R-99-PN"])
        else:
            target_fiscal_codes.extend(["R-99-PN"])

        chosen_fiscal = None
        for fcode in target_fiscal_codes:
            for row in fiscal_rows:
                rcode = str(row.get("code") or "").strip().upper()
                if rcode == fcode:
                    chosen_fiscal = row
                    break
            if chosen_fiscal:
                break
        if chosen_fiscal is None and target_fiscal_codes:
            for row in fiscal_rows:
                label = _norm_lookup(row.get("name") or row.get("regime_name") or row.get("description") or "")
                if "no aplica" in label or "otros" in label:
                    chosen_fiscal = row
                    break
        if chosen_fiscal:
            resolved["fiscal_regime_id"] = str(chosen_fiscal.get("id") or "").strip()
            resolved["fiscal_regime_code"] = str(chosen_fiscal.get("code") or "").strip()
            resolved["fiscal_regime_name"] = str(
                chosen_fiscal.get("name") or chosen_fiscal.get("regime_name") or chosen_fiscal.get("description") or ""
            ).strip()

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
    # Match strictly by NIT when provided so a reused email never hijacks another document's tenant.
    tenant = order.provisioned_tenant
    if tenant is None:
        if nit:
            tenant = Tenant.objects.filter(nit=nit).first()
        elif billing_email:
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

    # 2. Company record (scoped to environment) — match strictly by NIT when provided so an
    #    archived company with a DIFFERENT document is never reactivated or mixed with a new checkout.
    was_company_archived = False
    company = order.provisioned_company
    if company is None:
        base_qs = Company.objects.filter(environment=env, is_platform_issuer=False)
        if nit:
            company = base_qs.filter(nit=nit).order_by("archived_at").first()
        elif billing_email:
            company = base_qs.filter(email__iexact=billing_email).order_by("archived_at").first()

        catalog_fields = resolve_company_matias_catalog_fields(env, billing)
        if company is None:
            # NEVER reassign another document's email automatically in checkout/production.
            if billing_email:
                email_conflict = Company.objects.filter(environment=env, email__iexact=billing_email).first()
                if email_conflict is not None:
                    write_audit_log(
                        action="checkout_email_document_conflict",
                        entity="companies.Company",
                        entity_id=None,
                        status=AuditLog.STATUS_ERROR,
                        message="Conflicto de correo con otro documento al aprovisionar cliente tras pago Wompi.",
                        metadata={
                            "reference": order.reference,
                            "conflicting_company_id": str(email_conflict.pk),
                            "conflicting_nit": email_conflict.nit,
                            "conflicting_archived": bool(email_conflict.archived_at),
                            "new_nit": nit or holder["document_number"],
                        },
                    )
                    raise ValidationError(
                        f"El correo {billing_email} ya está registrado con otro número de documento ({email_conflict.nit}). "
                        "No se reasignó automáticamente; usa otro correo o solicita soporte."
                    )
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
                accounting_regime_id=catalog_fields["accounting_regime_id"],
                accounting_regime_code=catalog_fields["accounting_regime_code"],
                accounting_regime_name=catalog_fields["accounting_regime_name"],
                fiscal_regime_id=catalog_fields["fiscal_regime_id"],
                fiscal_regime_code=catalog_fields["fiscal_regime_code"],
                fiscal_regime_name=catalog_fields["fiscal_regime_name"] or str(billing.get("tax_regime") or ""),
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
            if catalog_fields["accounting_regime_id"]:
                company.accounting_regime_id = catalog_fields["accounting_regime_id"]
            if catalog_fields["accounting_regime_code"]:
                company.accounting_regime_code = catalog_fields["accounting_regime_code"]
            if catalog_fields["accounting_regime_name"]:
                company.accounting_regime_name = catalog_fields["accounting_regime_name"]
            if catalog_fields["fiscal_regime_id"]:
                company.fiscal_regime_id = catalog_fields["fiscal_regime_id"]
            if catalog_fields["fiscal_regime_code"]:
                company.fiscal_regime_code = catalog_fields["fiscal_regime_code"]
            if catalog_fields["fiscal_regime_name"]:
                company.fiscal_regime_name = catalog_fields["fiscal_regime_name"]
            elif billing.get("tax_regime"):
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


def _sync_company_and_quota_with_matias(
    company: Company,
    subscription: Subscription,
    order: CheckoutOrder,
    *,
    matias_password: str | None = None,
) -> None:
    """
    Fail-safe MATIAS provisioning reusing CompanyApplicationService.ensure_remote_company
    and matias_quota_service.
    - For brand-new customers: executes idempotent POST /company/{parent_uuid}/customer,
      verifies client_uuid via GET, and only then assigns the document quota.
    - For existing/archived customers: reactivates, updates fiscal fields, and syncs quota.
    - Never invents MATIAS/DIAN catalog IDs; never rolls back an already-paid subscription.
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

        # 0. Backfill any missing real MATIAS catalog IDs from synced catalogs before remote create/update
        missing_catalog = any(
            not str(getattr(company, field, "") or "").strip().isdigit()
            for field in (
                "identity_document_id",
                "organization_type_id",
                "accounting_regime_id",
                "fiscal_regime_id",
                "country_id",
                "city_id",
            )
        )
        if missing_catalog:
            cat = resolve_company_matias_catalog_fields(company.environment, order.billing_data or {})
            changed_fields: list[str] = []
            for field in (
                "identity_document_id",
                "identity_document_code",
                "identity_document_name",
                "organization_type_id",
                "organization_type_code",
                "organization_type_name",
                "accounting_regime_id",
                "accounting_regime_code",
                "accounting_regime_name",
                "fiscal_regime_id",
                "fiscal_regime_code",
                "fiscal_regime_name",
                "country_id",
                "department_id",
                "city_id",
            ):
                val = cat.get(field) or ""
                if val and not str(getattr(company, field, "") or "").strip():
                    setattr(company, field, val)
                    changed_fields.append(field)
            if changed_fields:
                changed_fields.append("updated_at")
                company.save(update_fields=changed_fields)

        # 1. Idempotently link, reactivate, update, or CREATE the remote customer in MATIAS
        link = None
        remote_result = {"ok": False, "action": "not_run", "error": ""}
        service = CompanyApplicationService(environment=company.environment, user=None, request=None)
        try:
            remote_result = service.ensure_remote_company(
                company,
                password=matias_password,
                request_id=f"checkout-{order.reference}"[:80],
            )
            link = remote_result.get("link")
            action = str(remote_result.get("action") or "")
            audit_action_map = {
                "created": "checkout_matias_company_created",
                "reactivated": "checkout_matias_company_reactivated",
                "updated": "checkout_matias_company_updated",
                "linked_existing": "checkout_matias_company_linked",
            }
            audit_action = audit_action_map.get(action, "checkout_matias_company_sync_warning")
            write_audit_log(
                action=audit_action,
                entity="companies.Company",
                entity_id=None,
                status=AuditLog.STATUS_SUCCESS if remote_result.get("ok") else AuditLog.STATUS_WARNING,
                message=(
                    f"Cliente sincronizado en MATIAS ({action})."
                    if remote_result.get("ok")
                    else f"No se pudo completar el alta/sincronización en MATIAS ({action})."
                ),
                error_message=str(remote_result.get("error") or "")[:300],
                metadata={
                    "reference": order.reference,
                    "company_id": str(company.id),
                    "environment": company.environment,
                    "action": action,
                    "client_uuid": getattr(link, "matias_client_uuid", "") if link else "",
                    "missing": remote_result.get("missing") or [],
                },
            )
        except Exception as exc:
            write_audit_log(
                action="checkout_matias_company_sync_warning",
                entity="companies.Company",
                entity_id=None,
                status=AuditLog.STATUS_WARNING,
                message="No se pudo sincronizar/crear automáticamente la empresa en MATIAS tras el pago.",
                error_message=str(exc),
                metadata={"reference": order.reference, "company_id": str(company.id), "environment": company.environment},
            )

        if link is None:
            link = company.provider_links.filter(
                provider=CompanyProviderLink.PROVIDER_MATIAS,
                environment=company.environment,
            ).first()

        # 2. Only assign document quota once the company has a verified active client_uuid in MATIAS
        if not link or not link.matias_client_uuid or not link.enabled_in_provider:
            reason = str(remote_result.get("error") or getattr(link, "last_error_message", "") or "Empresa pendiente de alta en MATIAS (sin client_uuid).")
            subscription.matias_sync_status = "error" if remote_result.get("action") in ("missing_catalog_ids", "create_rejected", "enable_failed", "lookup_failed") else "not_synced"
            subscription.matias_sync_error = reason[:500]
            subscription.save(update_fields=["matias_sync_status", "matias_sync_error", "updated_at"])
            write_audit_log(
                action="checkout_matias_quota_pending",
                entity="subscriptions.Subscription",
                entity_id=subscription.id,
                status=AuditLog.STATUS_WARNING,
                message="Cuota MATIAS en espera: el cliente aún no tiene client_uuid activo en el proveedor.",
                error_message=reason[:300],
                metadata={"reference": order.reference, "company_id": str(company.id)},
            )
            return

        sync_result = sync_subscription_quota(subscription, actor=None, strict=False)
        ensure_invoicing_module_balance(subscription, company=company)
        write_audit_log(
            action="checkout_matias_quota_synced" if (sync_result or {}).get("synced") else "checkout_matias_quota_pending",
            entity="subscriptions.Subscription",
            entity_id=subscription.id,
            status=AuditLog.STATUS_SUCCESS if (sync_result or {}).get("synced") else AuditLog.STATUS_WARNING,
            message="Sincronización automática de cuota MATIAS tras pago Wompi.",
            metadata={"reference": order.reference, "result": sync_result, "client_uuid": link.matias_client_uuid},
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
                  <td style="padding:11px 0;border-bottom:1px solid #E6F1FA;vertical-align:top;color:#526E85;font-size:13px;line-height:1.45;">
                    Certificado digital anual
                    <div style="font-size:11px;color:#7890A5;margin-top:2px;">Vigente hasta {cert_valid_until_label}</div>
                  </td>
                  <td style="padding:11px 0 11px 12px;border-bottom:1px solid #E6F1FA;vertical-align:top;text-align:right;white-space:nowrap;font-weight:700;font-size:13px;color:{'#102F4B' if cert_cents > 0 else '#178C68'};">{escape(cert_label)}{' COP' if cert_cents > 0 else ''}</td>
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
            f"""<tr>
                      <td style="padding:9px 0;border-bottom:1px solid #D9ECFA;color:#526E85;font-size:13px;vertical-align:middle;">Contraseña temporal</td>
                      <td style="padding:9px 0 9px 10px;border-bottom:1px solid #D9ECFA;text-align:right;vertical-align:middle;">
                        <span style="display:inline-block;background-color:#FFFFFF;border:1px solid #BFDDFB;border-radius:8px;padding:4px 10px;font-family:'SFMono-Regular',Consolas,'Liberation Mono',Menlo,monospace;font-size:14px;font-weight:700;letter-spacing:.03em;color:#1D5FA8;">{escape(temp_password)}</span>
                      </td>
                    </tr>"""
        )
        access_note = (
            "Al ingresar por primera vez, Nuvvi te pedirá crear tu contraseña personal y volver a iniciar sesión. "
            "Tu usuario siempre será tu número de documento."
        )
    else:
        temp_pwd_text = ""
        temp_pwd_html = ""
        access_note = (
            "Tu cuenta ya estaba activa en Nuvvi. Puedes ingresar directamente con tu usuario (número de documento) y tu contraseña actual."
        )

    include_einvoice_notice = subscription is None or bool(subscription.requires_electronic_invoice)
    einvoice_text = (
        f"\n\nFACTURA ELECTRÓNICA\n"
        f"Tu factura electrónica del pago se enviará directamente a {billing_email}.\n"
        if include_einvoice_notice
        else "\n"
    )
    einvoice_html = (
        f"""<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 22px;background-color:#ECFDF5;border:1px solid #A7F3D0;border-radius:14px;">
              <tr>
                <td style="padding:14px 16px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;font-size:13px;line-height:1.5;color:#065F46;">
                  <strong style="color:#047857;">Factura electrónica DIAN:</strong>
                  Enviaremos tu factura del pago directamente a <strong style="color:#064E3B;">{escape(billing_email)}</strong>.
                </td>
              </tr>
            </table>"""
        if include_einvoice_notice
        else ""
    )

    subject = f"¡Gracias por suscribirte a Nuvvi! Tu cuenta y acceso a {order.offer_name}"
    preheader = f"Pago confirmado por {paid_label} COP. Tu plan {order.offer_name} ({cycle_label}) ya está activo."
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
    html_message = f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1.0" />
  <meta name="x-apple-disable-message-reformatting" />
  <meta name="color-scheme" content="light dark" />
  <meta name="supported-color-schemes" content="light dark" />
  <title>{escape(subject)}</title>
  <style>
    :root {{ color-scheme: light dark; supported-color-schemes: light dark; }}
    @media only screen and (max-width: 600px) {{
      .nv-container {{ padding: 16px 10px !important; }}
      .nv-pad {{ padding: 24px 18px !important; }}
      .nv-title {{ font-size: 22px !important; line-height: 1.25 !important; }}
      .nv-total {{ font-size: 26px !important; }}
    }}
  </style>
</head>
<body style="margin:0;padding:0;background-color:#F2F6FB;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;-webkit-font-smoothing:antialiased;color:#102F4B;">
  <!-- Preheader oculto para vista previa limpia en Gmail/Apple Mail -->
  <div style="display:none;max-height:0;overflow:hidden;opacity:0;mso-hide:all;font-size:1px;line-height:1px;color:#F2F6FB;">
    {escape(preheader)}&nbsp;&zwnj;&nbsp;&zwnj;&nbsp;&zwnj;&nbsp;&zwnj;&nbsp;&zwnj;&nbsp;&zwnj;
  </div>

  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#F2F6FB;">
    <tr>
      <td align="center" class="nv-container" style="padding:32px 16px;">
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:600px;background-color:#FFFFFF;border:1px solid #DCE8F5;border-radius:22px;overflow:hidden;box-shadow:0 12px 36px rgba(16,47,75,0.08);">
          <!-- Barra superior de marca (segura en modo claro y oscuro) -->
          <tr>
            <td style="height:5px;background-color:#246FC1;font-size:0;line-height:0;">&nbsp;</td>
          </tr>

          <!-- Cabecera limpia de alto contraste (evita inversión oscura sobre gradiente en Gmail iOS) -->
          <tr>
            <td class="nv-pad" style="padding:30px 32px 20px;text-align:center;background-color:#FFFFFF;border-bottom:1px solid #EEF4FA;">
              <img src="{base_url}/logo-favicon-nuvvi.png" alt="Nuvvi" width="54" height="54" style="display:block;margin:0 auto 12px;width:54px;height:54px;object-fit:contain;border:0;" />
              <div style="display:inline-block;background-color:#E6F7F0;border:1px solid #A7E6D1;color:#0F7655;font-size:11px;font-weight:700;letter-spacing:.07em;text-transform:uppercase;padding:5px 12px;border-radius:999px;margin-bottom:12px;">
                &#10003;&nbsp; Pago confirmado &middot; Cuenta activa
              </div>
              <h1 class="nv-title" style="margin:0;font-size:24px;line-height:1.25;font-weight:800;letter-spacing:-0.02em;color:#102F4B;">
                &iexcl;Gracias por suscribirte a Nuvvi!
              </h1>
              <p style="margin:8px 0 0;font-size:14px;line-height:1.45;color:#526E85;">
                {escape(order.offer_name)} &middot; Facturaci&oacute;n {cycle_label}
              </p>
            </td>
          </tr>

          <!-- Cuerpo principal -->
          <tr>
            <td class="nv-pad" style="padding:26px 32px 30px;background-color:#FFFFFF;">
              <p style="margin:0 0 8px;font-size:15px;line-height:1.5;color:#102F4B;">
                Hola <strong>{escape(user.full_name)}</strong>,
              </p>
              <p style="margin:0 0 22px;font-size:14px;line-height:1.65;color:#526E85;">
                Confirmamos tu pago correctamente. Tu cuenta empresarial y tu suscripci&oacute;n ya est&aacute;n activas y listas para usar.
              </p>

              <!-- Resumen destacado del pago -->
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 22px;background-color:#F8FBFF;border:1px solid #DCE8F5;border-radius:16px;">
                <tr>
                  <td style="padding:18px 20px;">
                    <p style="margin:0 0 4px;font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:#6C8398;">Total pagado hoy</p>
                    <p class="nv-total" style="margin:0;font-size:28px;line-height:1.15;font-weight:800;letter-spacing:-0.02em;color:#246FC1;">{escape(paid_label)} <span style="font-size:14px;font-weight:700;color:#526E85;">COP</span></p>
                    <p style="margin:6px 0 0;font-size:12px;color:#526E85;">
                      Estado: <strong style="color:#0F7655;">Pagado y activo</strong> &middot; Pr&oacute;ximo cobro: <strong style="color:#102F4B;">{next_payment_label}</strong>
                    </p>
                  </td>
                </tr>
              </table>

              <!-- Detalle estructurado -->
              <p style="margin:0 0 6px;font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:#246FC1;">Detalle de tu pago y suscripci&oacute;n</p>
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 22px;border-collapse:collapse;">
                <tr>
                  <td style="padding:11px 0;border-bottom:1px solid #E6F1FA;vertical-align:top;color:#526E85;font-size:13px;">Plan / Combo</td>
                  <td style="padding:11px 0 11px 12px;border-bottom:1px solid #E6F1FA;vertical-align:top;text-align:right;font-weight:700;font-size:13px;color:#102F4B;">{escape(order.offer_name)} ({cycle_label})</td>
                </tr>
                <tr>
                  <td style="padding:11px 0;border-bottom:1px solid #E6F1FA;vertical-align:top;color:#526E85;font-size:13px;">Capacidad incluida</td>
                  <td style="padding:11px 0 11px 12px;border-bottom:1px solid #E6F1FA;vertical-align:top;text-align:right;font-weight:700;font-size:13px;color:#102F4B;">{escape(docs_label)}</td>
                </tr>
                <tr>
                  <td style="padding:11px 0;border-bottom:1px solid #E6F1FA;vertical-align:top;color:#526E85;font-size:13px;">Suscripci&oacute;n ({cycle_label})</td>
                  <td style="padding:11px 0 11px 12px;border-bottom:1px solid #E6F1FA;vertical-align:top;text-align:right;white-space:nowrap;font-weight:700;font-size:13px;color:#102F4B;">{escape(plan_label)} COP</td>
                </tr>
                {cert_html_row}
                <tr>
                  <td style="padding:11px 0;border-bottom:1px solid #E6F1FA;vertical-align:top;color:#526E85;font-size:13px;">Referencia</td>
                  <td style="padding:11px 0 11px 12px;border-bottom:1px solid #E6F1FA;vertical-align:top;text-align:right;">
                    <span style="display:inline-block;background-color:#F2F6FB;border-radius:6px;padding:2px 7px;font-family:'SFMono-Regular',Consolas,'Liberation Mono',Menlo,monospace;font-size:12px;font-weight:600;color:#102F4B;">{escape(order.reference)}</span>
                  </td>
                </tr>
                <tr>
                  <td style="padding:11px 0;border-bottom:1px solid #E6F1FA;vertical-align:top;color:#526E85;font-size:13px;">Activaci&oacute;n</td>
                  <td style="padding:11px 0 11px 12px;border-bottom:1px solid #E6F1FA;vertical-align:top;text-align:right;font-size:13px;color:#102F4B;">{paid_at_label}</td>
                </tr>
                <tr>
                  <td style="padding:11px 0 0;vertical-align:top;font-weight:700;color:#102F4B;font-size:13px;">Pr&oacute;ximo cobro ({cycle_label})</td>
                  <td style="padding:11px 0 0 12px;vertical-align:top;text-align:right;white-space:nowrap;font-weight:800;font-size:13px;color:#246FC1;">{next_payment_label} &middot; {escape(plan_label)} COP</td>
                </tr>
              </table>

              <!-- Tarjeta de datos de acceso -->
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 24px;background-color:#F0F7FF;border:1px solid #C6E0FA;border-radius:16px;">
                <tr>
                  <td style="padding:18px 20px;">
                    <p style="margin:0 0 8px;font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:#1D5FA8;">Tus datos de acceso</p>
                    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:collapse;">
                      <tr>
                        <td style="padding:8px 0;border-bottom:1px solid #D9ECFA;color:#526E85;font-size:13px;">Usuario (documento)</td>
                        <td style="padding:8px 0 8px 10px;border-bottom:1px solid #D9ECFA;text-align:right;font-weight:700;font-size:14px;color:#102F4B;">{escape(username)}</td>
                      </tr>
                      {temp_pwd_html}
                      <tr>
                        <td style="padding:8px 0 0;color:#526E85;font-size:13px;">Correo</td>
                        <td style="padding:8px 0 0 10px;text-align:right;font-size:13px;font-weight:600;color:#102F4B;word-break:break-all;">{escape(user.email)}</td>
                      </tr>
                    </table>
                    <p style="margin:12px 0 0;font-size:12px;line-height:1.55;color:#39566F;">{escape(access_note)}</p>
                  </td>
                </tr>
              </table>

              <!-- Botón principal -->
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 22px;">
                <tr>
                  <td align="center">
                    <a href="{cta_url}" style="display:block;width:100%;box-sizing:border-box;background-color:#246FC1;color:#FFFFFF;text-decoration:none;font-weight:700;font-size:15px;line-height:1;padding:15px 24px;border-radius:12px;text-align:center;">
                      {cta_label}
                    </a>
                  </td>
                </tr>
              </table>

              {einvoice_html}

              <p style="margin:0;font-size:12px;line-height:1.6;color:#6C8398;text-align:center;">
                &iquest;Necesitas ayuda con tu habilitaci&oacute;n DIAN? Responde a este correo o escr&iacute;benos desde tu panel.
              </p>
            </td>
          </tr>

          <!-- Pie de página -->
          <tr>
            <td style="padding:18px 24px;background-color:#F8FBFF;border-top:1px solid #E6F1FA;text-align:center;">
              <p style="margin:0;font-size:12px;font-weight:700;color:#39566F;">NUVVI <span style="font-weight:400;color:#7890A5;">by Hennesy</span></p>
              <p style="margin:4px 0 0;font-size:11px;color:#7890A5;">Facturaci&oacute;n electr&oacute;nica y gesti&oacute;n empresarial en Colombia</p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""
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

        holder = resolve_account_holder(order)
        email = holder["email"]
        if not email:
            return order

        doc_num = holder["document_number"]
        id_type = DOC_TYPE_TO_USER_ID.get(holder["document_type"], "cc")

        user = order.provisioned_user
        was_user_inactive = False
        if user is None:
            # Match by document number (identification_number) FIRST so a reused email never hijacks
            # another person's account or overwrites their document number.
            existing_user = None
            if doc_num:
                existing_user = User.objects.filter(
                    identification_number=doc_num,
                    is_staff=False,
                    is_superuser=False,
                ).first()
            if existing_user is None:
                email_user = User.objects.filter(email__iexact=email).first()
                if email_user is not None:
                    same_doc = not doc_num or not email_user.identification_number or email_user.identification_number == doc_num
                    if same_doc or email_user.is_staff or email_user.is_superuser:
                        existing_user = email_user
                    else:
                        write_audit_log(
                            action="checkout_user_email_document_conflict",
                            entity="accounts.User",
                            entity_id=email_user.pk,
                            status=AuditLog.STATUS_ERROR,
                            message="Conflicto de correo con usuario de otro documento al aprovisionar cuenta tras pago Wompi.",
                            metadata={
                                "reference": order.reference,
                                "conflicting_user_id": email_user.pk,
                                "conflicting_document": email_user.identification_number,
                                "conflicting_active": bool(email_user.is_active),
                                "new_document": doc_num,
                            },
                        )
                        raise ValidationError(
                            f"El correo {email} ya pertenece a otra cuenta con documento {email_user.identification_number}. "
                            "No se reasignó automáticamente; usa otro correo o solicita soporte."
                        )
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

    # External side-effects outside DB lock (each stage checked independently so an already-sent
    # welcome email NEVER blocks recovery of pending MATIAS sync, quota assignment, or invoice emission).
    if company is not None and subscription is not None:
        link = company.provider_links.filter(
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            environment=company.environment,
        ).first()
        needs_matias_sync = (
            not link
            or not link.matias_client_uuid
            or not link.enabled_in_provider
            or subscription.matias_sync_status != "synced"
        )
        if needs_matias_sync:
            _sync_company_and_quota_with_matias(
                company,
                subscription,
                order,
                matias_password=token_to_send or None,
            )

    # Create/emit Nuvvi's own Casa de Software electronic invoice (skip only when already VALIDATED
    # or when an emission attempt is actively in flight).
    should_run_invoice = bool(subscription is None or subscription.requires_electronic_invoice)
    if should_run_invoice:
        try:
            from apps.invoicing.models import InvoiceEmissionAttempt, SalesInvoice
            from apps.invoicing.platform_issuer import (
                create_subscription_invoice_for_order,
                get_or_init_platform_issuer,
                resolve_platform_environment,
            )

            plat_env = resolve_platform_environment(order.environment)
            plat_company, _ = get_or_init_platform_issuer(plat_env, actor=None)
            inv_existing = SalesInvoice.objects.filter(
                company=plat_company,
                customer_snapshot__checkout_order_reference=order.reference,
            ).first()
            already_validated = bool(inv_existing and inv_existing.status == SalesInvoice.STATUS_VALIDATED)
            has_active_attempt = bool(
                inv_existing
                and inv_existing.emission_attempts.filter(
                    status__in=(InvoiceEmissionAttempt.STATUS_QUEUED, InvoiceEmissionAttempt.STATUS_SENDING)
                ).exists()
            )
            if not already_validated and not has_active_attempt:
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

    # Send exactly ONE unified welcome email (purchase confirmation + access credentials) using an
    # atomic conditional claim so concurrent webhook/polling calls never send duplicate emails.
    should_attempt_welcome_email = False
    if user is not None:
        if token_to_send or not user.must_change_password or user.is_staff or user.is_superuser:
            should_attempt_welcome_email = True
        elif (
            user.invitation_sent_at is None
            or (timezone.now() - user.invitation_sent_at).total_seconds() > 30
        ):
            # Previous attempt likely failed while sending after setting temp_password;
            # wait 30s so a concurrent thread holding the fresh password is never preempted.
            should_attempt_welcome_email = True

    if user is not None and should_attempt_welcome_email:
        claimed_at = timezone.now()
        claimed = CheckoutOrder.objects.filter(
            pk=order.pk,
            welcome_email_sent_at__isnull=True,
        ).update(welcome_email_sent_at=claimed_at, updated_at=claimed_at)
        if claimed:
            order.welcome_email_sent_at = claimed_at
            if (
                not token_to_send
                and user.must_change_password
                and not user.is_staff
                and not user.is_superuser
            ):
                retry_temp_password = _generate_temp_password()
                user.set_password(retry_temp_password)
                user.invitation_sent_at = claimed_at
                user.save(update_fields=["password", "invitation_sent_at", "updated_at"])
                token_to_send = retry_temp_password
            try:
                delivery_ref = _send_plan_activated_email(order, user, subscription, token_to_send)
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
                    message=f"Correo unificado de plan activado y acceso enviado ({order.reference}).",
                    metadata={
                        "reference": order.reference,
                        "email": user.email,
                        "username": user.username,
                        "delivery_ref": delivery_ref,
                        "includes_temp_password": bool(token_to_send),
                        "subscription_id": subscription.id if subscription else None,
                    },
                )
            except Exception as exc:
                CheckoutOrder.objects.filter(
                    pk=order.pk,
                    welcome_email_sent_at=claimed_at,
                ).update(welcome_email_sent_at=None, updated_at=timezone.now())
                order.welcome_email_sent_at = None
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
