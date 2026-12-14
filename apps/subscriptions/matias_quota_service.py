from datetime import date
from zoneinfo import ZoneInfo

from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.companies.models import Company, CompanyProviderLink
from apps.dian.matias_service import decrypt_secret, get_connection, matias_request
from .models import Subscription, SubscriptionHistory
from .services import add_billing_period

BOGOTA_TZ = ZoneInfo("America/Bogota")


def resolve_tenant_provider_link(subscription):
    """Resolve the active MATIAS CompanyProviderLink for the subscription's tenant."""
    links = (
        CompanyProviderLink.objects.select_related("company")
        .filter(
            company__tenant_id=subscription.tenant_id,
            company__archived_at__isnull=True,
            company__local_status=Company.LOCAL_ACTIVE,
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            provider_status=CompanyProviderLink.STATUS_REGISTERED,
            enabled_in_provider=True,
        )
        .exclude(matias_client_uuid="")
    )
    # Prefer production link if present, otherwise sandbox
    return (
        links.filter(environment=CompanyProviderLink.ENVIRONMENT_PRODUCTION).first()
        or links.first()
    )


def compute_base_quota(subscription):
    """Calculate base document quota from the subscription's snapshotted limits/plan."""
    limits = (subscription.effective_limits or {}).get("invoicing") or {}
    monthly = limits.get("max_documents_per_month")
    annual = limits.get("annual_document_quota")

    if monthly is None and subscription.plan_id:
        monthly = subscription.plan.max_documents_per_month
    if annual is None and subscription.plan_id:
        annual = subscription.plan.annual_document_quota

    cycle = subscription.billing_cycle
    if cycle == Subscription.BillingCycle.YEARLY:
        if annual and int(annual) > 0:
            return int(annual)
        if monthly and int(monthly) > 0:
            return int(monthly) * 12
        return 0

    multiplier = {
        Subscription.BillingCycle.MONTHLY: 1,
        Subscription.BillingCycle.QUARTERLY: 3,
        Subscription.BillingCycle.SEMIANNUAL: 6,
    }.get(cycle, 1)

    if monthly and int(monthly) > 0:
        return int(monthly) * multiplier
    if annual and int(annual) > 0:
        return max(1, int(annual) // 12) * multiplier
    return 0


def _to_bogota_date(dt) -> date:
    if dt is None:
        return timezone.now().astimezone(BOGOTA_TZ).date()
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    return dt.astimezone(BOGOTA_TZ).date()


def _extract_error_message(resp, fallback):
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    msg = data.get("message") or data.get("detail") or resp.get("error") or fallback
    return str(msg)


def fetch_software_house_pool_summary(environment="sandbox"):
    """Query NUVVI's software-house document pool in MATIAS (GET /memberships/summary)."""
    connection = get_connection(environment)
    token = decrypt_secret(connection.encrypted_access_token)
    if not connection.enabled or not token:
        return {
            "connected": False,
            "environment": connection.environment,
            "reason": "La conexión con MATIAS no está habilitada o no tiene token configurado.",
        }

    resp = matias_request(connection, "memberships/summary", method="GET", token=token)
    if not resp.get("ok"):
        return {
            "connected": False,
            "environment": connection.environment,
            "status_code": resp.get("status_code"),
            "reason": _extract_error_message(resp, "No se pudo consultar la bolsa de documentos en MATIAS."),
        }

    payload = resp.get("data") or {}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    limit = int(data.get("limit") or 0)
    consumed = int(data.get("consumed") or 0)
    is_unlimited = bool(data.get("is_unlimited"))
    assigned_quotas = data.get("assigned_quotas") or {}
    assigned_rows = assigned_quotas.get("data") if isinstance(assigned_quotas, dict) else []
    assigned_total = sum(int(row.get("assigned_documents") or 0) for row in assigned_rows if isinstance(row, dict))
    available = max(0, limit - consumed) if not is_unlimited else None

    return {
        "connected": True,
        "environment": connection.environment,
        "type": data.get("type", ""),
        "plan_name": data.get("plan_name", ""),
        "is_unlimited": is_unlimited,
        "valid_until": data.get("valid_until"),
        "limit": limit,
        "consumed": consumed,
        "available": available,
        "assigned_total": assigned_total,
    }


def fetch_client_matias_summary(subscription):
    """Query a client's quota & consumption in MATIAS (GET /memberships/summary?client_uuid=...)."""
    link = resolve_tenant_provider_link(subscription)
    if not link:
        raise ValidationError("El cliente no tiene un client_uuid activo y registrado en MATIAS.")
    connection = get_connection(link.environment)
    token = decrypt_secret(connection.encrypted_access_token)
    if not connection.enabled or not token:
        raise ValidationError(f"La conexión MATIAS ({link.environment}) no está habilitada o no tiene token.")

    resp = matias_request(
        connection,
        f"memberships/summary?client_uuid={link.matias_client_uuid}",
        method="GET",
        token=token,
    )
    if not resp.get("ok"):
        msg = _extract_error_message(resp, "No se pudo consultar el consumo del cliente en MATIAS.")
        subscription.matias_sync_error = msg
        subscription.save(update_fields=["matias_sync_error", "updated_at"])
        raise ValidationError({"matias": msg})

    payload = resp.get("data") or {}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    assigned = int(data.get("limit") or subscription.matias_assigned_documents or 0)
    consumed = int(data.get("consumed") or 0)
    available = max(0, assigned - consumed)
    percent = round((consumed / assigned) * 100, 1) if assigned > 0 else 0.0

    subscription.matias_assigned_documents = assigned
    subscription.matias_consumed_documents = consumed
    subscription.matias_last_synced_at = timezone.now()
    subscription.matias_sync_error = ""
    if data.get("type") == "client_quota":
        subscription.matias_sync_status = "synced"
    subscription.save(
        update_fields=[
            "matias_assigned_documents",
            "matias_consumed_documents",
            "matias_last_synced_at",
            "matias_sync_error",
            "matias_sync_status",
            "updated_at",
        ]
    )

    return {
        "client_uuid": link.matias_client_uuid,
        "environment": link.environment,
        "type": data.get("type", ""),
        "plan_name": data.get("plan_name", ""),
        "assigned_documents": assigned,
        "consumed_documents": consumed,
        "available_documents": available,
        "consumption_percent": percent,
        "valid_until": data.get("valid_until"),
        "sync_status": subscription.matias_sync_status,
        "last_synced_at": subscription.matias_last_synced_at.isoformat(),
    }


def apply_renewal_rollover(subscription, new_period_start, *, refresh_from_matias=True):
    """Compute unused documents carryover (up to 1 year) when renewing a monthly/periodic subscription."""
    if subscription.billing_cycle == Subscription.BillingCycle.YEARLY:
        subscription.rollover_documents = 0
        subscription.rollover_expires_at = add_billing_period(new_period_start, Subscription.BillingCycle.YEARLY)
        return 0

    if refresh_from_matias:
        try:
            fetch_client_matias_summary(subscription)
        except ValidationError:
            pass

    if subscription.rollover_expires_at is None:
        subscription.rollover_expires_at = add_billing_period(
            subscription.current_period_start, Subscription.BillingCycle.YEARLY
        )

    if new_period_start >= subscription.rollover_expires_at:
        # 1-year rollover window elapsed: reset accumulated documents
        subscription.rollover_documents = 0
        subscription.rollover_expires_at = add_billing_period(new_period_start, Subscription.BillingCycle.YEARLY)
        return 0

    unused = max(0, int(subscription.matias_assigned_documents or 0) - int(subscription.matias_consumed_documents or 0))
    subscription.rollover_documents = unused
    return unused


def sync_subscription_quota(subscription, *, actor=None, strict=False):
    """Assign or update the client's document quota in MATIAS (POST /memberships/quotas)."""
    base_quota = compute_base_quota(subscription)
    total_documents = base_quota + int(subscription.rollover_documents or 0)
    if total_documents <= 0:
        if strict:
            raise ValidationError({"quota": "El plan seleccionado no tiene cuota de documentos configurada."})
        return {"synced": False, "reason": "El plan no define cuota de documentos."}

    link = resolve_tenant_provider_link(subscription)
    if not link:
        msg = "El cliente no tiene un client_uuid activo y registrado en MATIAS."
        subscription.matias_sync_status = "not_synced"
        subscription.matias_sync_error = msg
        subscription.save(update_fields=["matias_sync_status", "matias_sync_error", "updated_at"])
        if strict:
            raise ValidationError({"matias": msg})
        return {"synced": False, "reason": msg}

    connection = get_connection(link.environment)
    token = decrypt_secret(connection.encrypted_access_token)
    if not connection.enabled or not token:
        msg = f"La conexión MATIAS ({link.environment}) no está habilitada o no tiene token configurado."
        subscription.matias_sync_status = "not_synced"
        subscription.matias_sync_error = msg
        subscription.save(update_fields=["matias_sync_status", "matias_sync_error", "updated_at"])
        if strict:
            raise ValidationError({"matias": msg})
        return {"synced": False, "reason": msg}

    if subscription.rollover_expires_at is None:
        subscription.rollover_expires_at = add_billing_period(
            subscription.current_period_start, Subscription.BillingCycle.YEARLY
        )

    start_date = _to_bogota_date(subscription.current_period_start)
    end_date = _to_bogota_date(subscription.current_period_end)

    payload = {
        "client_uuid": link.matias_client_uuid,
        "assigned_documents": total_documents,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
    }

    resp = matias_request(connection, "memberships/quotas", method="POST", token=token, payload=payload)
    if not resp.get("ok"):
        err_msg = _extract_error_message(resp, "MATIAS rechazó la asignación de cuota de documentos.")
        subscription.matias_sync_status = "error"
        subscription.matias_sync_error = err_msg
        subscription.save(update_fields=["matias_sync_status", "matias_sync_error", "updated_at"])
        SubscriptionHistory.objects.create(
            subscription=subscription,
            actor=actor,
            action="matias_quota_sync_error",
            from_status=subscription.status,
            to_status=subscription.status,
            details={"status_code": resp.get("status_code"), "error": err_msg, "requested_documents": total_documents},
        )
        raise ValidationError({"matias": err_msg})

    data = resp.get("data") or {}
    quota = data.get("quota") if isinstance(data.get("quota"), dict) else {}

    subscription.matias_sync_status = "synced"
    subscription.matias_quota_id = quota.get("id") or subscription.matias_quota_id
    subscription.matias_assigned_documents = int(quota.get("assigned_documents") or total_documents)
    subscription.matias_consumed_documents = int(quota.get("consumed_documents") or subscription.matias_consumed_documents or 0)
    subscription.matias_quota_start_date = start_date
    subscription.matias_quota_end_date = end_date
    subscription.matias_last_synced_at = timezone.now()
    subscription.matias_sync_error = ""
    subscription.save(
        update_fields=[
            "rollover_expires_at",
            "matias_sync_status",
            "matias_quota_id",
            "matias_assigned_documents",
            "matias_consumed_documents",
            "matias_quota_start_date",
            "matias_quota_end_date",
            "matias_last_synced_at",
            "matias_sync_error",
            "updated_at",
        ]
    )

    SubscriptionHistory.objects.create(
        subscription=subscription,
        actor=actor,
        action="matias_quota_synced",
        from_status=subscription.status,
        to_status=subscription.status,
        details={
            "environment": link.environment,
            "client_uuid": link.matias_client_uuid,
            "assigned_documents": subscription.matias_assigned_documents,
            "rollover_documents": subscription.rollover_documents,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
        },
    )

    ensure_invoicing_module_balance(subscription)
    return {
        "synced": True,
        "environment": link.environment,
        "client_uuid": link.matias_client_uuid,
        "assigned_documents": subscription.matias_assigned_documents,
        "consumed_documents": subscription.matias_consumed_documents,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
    }


def ensure_invoicing_module_balance(subscription, *, company=None):
    """Sincroniza el saldo local de facturación (`SubscriptionModuleBalance`) desde una suscripción activa."""
    from apps.billing.models import SubscriptionModuleBalance
    from apps.companies.models import Company
    from .models import Subscription

    if subscription.status not in (Subscription.Status.ACTIVE, Subscription.Status.TRIALING):
        return None
    now = timezone.now()
    if (
        not subscription.current_period_start
        or not subscription.current_period_end
        or not (subscription.current_period_start <= now < subscription.current_period_end)
    ):
        return None

    limits = subscription.limits_snapshot or {}
    quota = int(subscription.matias_assigned_documents or 0)
    if quota <= 0:
        base_quota = compute_base_quota(subscription)
        quota = base_quota + int(subscription.rollover_documents or 0)
    if quota <= 0:
        quota = int(limits.get("max_documents_per_month") or limits.get("annual_document_quota") or 0)
    if quota <= 0:
        return None

    companies = (
        [company]
        if company is not None
        else list(
            Company.objects.filter(
                tenant_id=subscription.tenant_id,
                local_status=Company.LOCAL_ACTIVE,
                archived_at__isnull=True,
            )
        )
    )
    last_balance = None
    for comp in companies:
        balance, created = SubscriptionModuleBalance.objects.get_or_create(
            subscription=subscription,
            company=comp,
            module=SubscriptionModuleBalance.Module.INVOICING,
            period_starts_at=subscription.current_period_start,
            period_ends_at=subscription.current_period_end,
            defaults={
                "tenant_id": subscription.tenant_id,
                "company_nit_snapshot": comp.nit,
                "quota": quota,
                "committed_documents": 0,
                "consumed_documents": int(subscription.matias_consumed_documents or 0),
                "status": SubscriptionModuleBalance.Status.ACTIVE,
            },
        )
        if not created:
            updates = []
            if balance.status != SubscriptionModuleBalance.Status.ACTIVE:
                balance.status = SubscriptionModuleBalance.Status.ACTIVE
                updates.append("status")
            if balance.quota != quota:
                balance.quota = quota
                updates.append("quota")
            if updates:
                updates.append("updated_at")
                balance.save(update_fields=updates)
        last_balance = balance
    return last_balance


def delete_client_matias_quota(subscription, *, actor=None):
    """Remove a client's assigned quota in MATIAS (DELETE /memberships/quotas/{client_uuid})."""
    link = resolve_tenant_provider_link(subscription)
    if not link:
        raise ValidationError("El cliente no tiene un client_uuid activo y registrado en MATIAS.")
    connection = get_connection(link.environment)
    token = decrypt_secret(connection.encrypted_access_token)
    if not connection.enabled or not token:
        raise ValidationError(f"La conexión MATIAS ({link.environment}) no está habilitada o no tiene token.")

    resp = matias_request(
        connection,
        f"memberships/quotas/{link.matias_client_uuid}",
        method="DELETE",
        token=token,
    )
    if not resp.get("ok"):
        raise ValidationError({"matias": _extract_error_message(resp, "No se pudo eliminar la cuota en MATIAS.")})

    subscription.matias_sync_status = "deleted"
    subscription.matias_assigned_documents = 0
    subscription.matias_last_synced_at = timezone.now()
    subscription.matias_sync_error = ""
    subscription.save(
        update_fields=[
            "matias_sync_status",
            "matias_assigned_documents",
            "matias_last_synced_at",
            "matias_sync_error",
            "updated_at",
        ]
    )
    SubscriptionHistory.objects.create(
        subscription=subscription,
        actor=actor,
        action="matias_quota_deleted",
        from_status=subscription.status,
        to_status=subscription.status,
        details={"client_uuid": link.matias_client_uuid, "environment": link.environment},
    )
    return {"deleted": True, "client_uuid": link.matias_client_uuid}
