from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .models import (
    BillingAlert, DocumentConsumptionRule, DocumentUsageRecord,
    DigitalCertificateRecord, ProviderCapacityPool, SubscriptionModuleBalance,
)

_VERIFIED_DIAN_USAGE_TOKEN = object()


def get_capacity_pool(*, lock=False):
    manager = ProviderCapacityPool.objects
    if lock:
        manager = manager.select_for_update()
    return manager.get_or_create(provider="matias")[0]


@transaction.atomic
def check_provider_transmission_capacity(quantity=1):
    pool = get_capacity_pool(lock=True)
    if not pool.capacity_verified or not pool.provider_period_starts_at or not pool.provider_period_ends_at:
        raise ValidationError("Transmisión bloqueada: verifica con Matías la capacidad y las fechas de renovación del proveedor.")
    now = timezone.now()
    if not pool.provider_period_starts_at <= now < pool.provider_period_ends_at:
        raise ValidationError("Transmisión bloqueada: el período confirmado de capacidad no está vigente.")
    projected = pool.documents_consumed + quantity
    if projected > min(pool.documents_purchased - pool.reserve_documents, pool.sales_block_threshold):
        raise ValidationError("Transmisión bloqueada para proteger la reserva de capacidad del proveedor.")
    for threshold, code, level, message in (
        (pool.review_threshold, "provider_usage_review", BillingAlert.Level.INFO, "El consumo global llegó a 3.500 documentos; revisa la capacidad."),
        (pool.expansion_threshold, "provider_usage_expansion", BillingAlert.Level.WARNING, "El consumo global llegó a 4.000 documentos; prepara la ampliación."),
        (pool.sales_block_threshold, "provider_usage_block", BillingAlert.Level.BLOCK, "El consumo global llegó a 4.500 documentos; protege la reserva y amplía capacidad."),
    ):
        if projected >= threshold:
            BillingAlert.objects.get_or_create(
                code=code, level=level, resolved_at__isnull=True,
                defaults={"message": message, "committed_documents": projected},
            )
    return {"remaining_documents": max(0, pool.sellable_capacity - pool.documents_consumed), "period_ends_at": pool.provider_period_ends_at}


@transaction.atomic
def check_capacity_for_commitment(additional_documents=0):
    pool = get_capacity_pool(lock=True)
    if not pool.capacity_verified or not pool.provider_period_starts_at or not pool.provider_period_ends_at:
        raise ValidationError("Capacidad bloqueada: verifica con Matías el cupo y su calendario de vigencia/renovación.")
    if pool.provider_period_ends_at <= timezone.now():
        raise ValidationError("El período de capacidad del proveedor venció; verifica la renovación antes de comprometer cupos.")
    committed = SubscriptionModuleBalance.objects.filter(status=SubscriptionModuleBalance.Status.ACTIVE).aggregate(
        total=Sum("committed_documents")
    )["total"] or 0
    projected = committed + additional_documents
    if projected > pool.sales_block_threshold or projected > pool.sellable_capacity:
        level, code, message = BillingAlert.Level.BLOCK, "provider_capacity_block", "La venta superaría el máximo preventivo de documentos comprometidos; amplía capacidad antes de vender."
        BillingAlert.objects.get_or_create(code=code, level=level, resolved_at__isnull=True, defaults={"message": message, "committed_documents": committed})
        raise ValidationError({"capacity": message})
    if projected >= pool.sales_block_threshold:
        level, code, message = BillingAlert.Level.BLOCK, "provider_capacity_block", "Se alcanzó el máximo preventivo de documentos comprometidos; no se venderá capacidad adicional."
    elif projected >= pool.expansion_threshold:
        level, code, message = BillingAlert.Level.WARNING, "provider_capacity_expansion", "Prepara la ampliación de capacidad del proveedor."
    elif projected >= pool.review_threshold:
        level, code, message = BillingAlert.Level.INFO, "provider_capacity_review", "Revisa la capacidad global disponible del proveedor."
    else:
        return {"committed": committed, "projected": projected, "sellable_capacity": pool.sellable_capacity, "can_commit": True}
    BillingAlert.objects.get_or_create(code=code, level=level, resolved_at__isnull=True, defaults={"message": message, "committed_documents": projected})
    return {"committed": committed, "projected": projected, "sellable_capacity": pool.sellable_capacity, "can_commit": True, "alert": message}


@transaction.atomic
def create_module_balance(*, data):
    # Keep the pool lock until the commitment row exists, so concurrent admin
    # actions cannot both pass against the same remaining capacity.
    check_capacity_for_commitment(data["committed_documents"])
    return SubscriptionModuleBalance.objects.create(**data)


def _record_balance_alert(balance, code, percent):
    BillingAlert.objects.get_or_create(
        code=code, balance=balance, resolved_at__isnull=True,
        defaults={
            "level": BillingAlert.Level.WARNING,
            "tenant": balance.tenant,
            "committed_documents": balance.committed_documents,
            "message": f"El módulo {balance.module} alcanzó {percent}% de su cupo ({balance.consumed_documents}/{balance.quota}).",
        },
    )


def record_document_usage(*, balance_id, tenant_id, company_nit, document_type, operation_identifier, quantity=1, status=DocumentUsageRecord.Status.SUCCEEDED, response_reference=""):
    """Reject legacy/manual usage writes; MATIAS must use the verified contract below."""
    raise ValidationError(
        "El consumo solo puede registrarse con record_verified_dian_usage() "
        "tras aceptación fiscal verificada."
    )


def record_verified_dian_usage(*, operation_id, dian_response):
    """Record usage for a persisted MATIAS operation after exact DIAN acceptance.

    MATIAS integration contract (apps/dian): after receiving the fiscal response,
    call ``record_verified_dian_usage(operation_id=operation.pk, dian_response=response_data)``.
    ``operation_id`` must identify an already-persisted MatiasDocumentOperation;
    the raw fiscal response must contain ``response.IsValid == "true"`` and
    ``response.StatusCode == "00"``. HTTP success alone is not sufficient. This
    function owns the billing transaction, tenant/company checks, commercial
    coverage check, idempotency and quota accounting. Do not call it for pending,
    failed, rejected, or client-provided responses. MATIAS preparation must use
    the same domain authorization contract:
    ``subscription.has_paid_access_at(at=now, company=company, module=module)``.
    The MATIAS preparation gate uses that same subscription helper. Do not infer
    payment authorization from subscription status or dates.
    """
    fiscal = dian_response.get("response") if isinstance(dian_response, dict) else None
    if not (
        isinstance(fiscal, dict)
        and fiscal.get("IsValid") == "true"
        and str(fiscal.get("StatusCode", "")) == "00"
    ):
        raise ValidationError("No hay aceptación DIAN verificable para registrar consumo.")
    from apps.dian.models import MatiasDocumentOperation
    try:
        operation = MatiasDocumentOperation.objects.select_related("balance", "company").get(pk=operation_id)
    except (MatiasDocumentOperation.DoesNotExist, TypeError, ValueError):
        raise ValidationError("La operación MATIAS debe estar persistida antes de registrar consumo.")
    if not getattr(operation, "balance_id", None):
        raise ValidationError("La operación MATIAS no tiene saldo asociado.")

    reference = str(
        dian_response.get("uuid") or dian_response.get("XmlDocumentKey")
        or fiscal.get("XmlDocumentKey") or ""
    )
    return _record_verified_document_usage(
        _authorization=_VERIFIED_DIAN_USAGE_TOKEN,
        balance_id=operation.balance_id,
        tenant_id=operation.balance.tenant_id,
        company_id=operation.company_id,
        company_nit=operation.balance.company_nit_snapshot,
        document_type=operation.document_type,
        operation_identifier=f"matias:{operation.pk}",
        response_reference=reference,
    )


@transaction.atomic
def _record_verified_document_usage(*, _authorization, balance_id, tenant_id, company_id, company_nit, document_type, operation_identifier, quantity=1, response_reference=""):
    if _authorization is not _VERIFIED_DIAN_USAGE_TOKEN:
        raise ValidationError("La escritura de consumo requiere la verificación interna de aceptación DIAN.")
    # Serialize idempotency keys globally, including retries that arrive through
    # different workers or balance rows.
    pool = get_capacity_pool(lock=True)
    balance = SubscriptionModuleBalance.objects.select_for_update().get(pk=balance_id)
    if balance.tenant_id != tenant_id or balance.company_nit_snapshot != company_nit:
        raise ValidationError("El saldo no corresponde a la empresa/NIT de la operación.")
    now = timezone.now()
    subscription = balance.subscription
    if balance.status != SubscriptionModuleBalance.Status.ACTIVE or not (balance.period_starts_at <= now < balance.period_ends_at):
        raise ValidationError("El saldo del módulo no está vigente para registrar consumo.")
    if (
        subscription.status not in (subscription.Status.ACTIVE, subscription.Status.TRIALING)
        or not (subscription.current_period_start <= now < subscription.current_period_end)
        or subscription.tenant_id != tenant_id
        or not subscription.has_paid_access_at(
            at=now, company=balance.company, module=balance.module,
        )
    ):
        raise ValidationError("La suscripción no tiene cobertura comercial efectiva para registrar consumo.")
    if balance.company_id != company_id:
        raise ValidationError("La operación y el saldo no corresponden a la misma empresa.")
    if balance.company_id:
        company = balance.company
        if company.nit != company_nit or company.tenant_id != tenant_id:
            raise ValidationError("La empresa/NIT no pertenece a la cuenta de la suscripción.")
    rule = DocumentConsumptionRule.objects.filter(document_type=document_type).first()
    if not rule or not rule.confirmed_with_provider:
        raise ValidationError({"document_type": "Consumo bloqueado: Matías aún no confirma si este tipo de operación consume capacidad."})
    if quantity < 1:
        raise ValidationError({"quantity": "La cantidad debe ser positiva."})

    record = DocumentUsageRecord.objects.select_for_update().filter(operation_identifier=operation_identifier).first()
    created = record is None
    if record:
        if (record.balance_id != balance.id or record.tenant_id != tenant_id
                or record.company_id != company_id
                or record.company_nit_snapshot != company_nit or record.document_type != document_type
                or record.quantity != quantity):
            raise ValidationError({"operation_identifier": "Este identificador ya se usó con otros datos; usa una clave distinta."})
        return record, False
    record = DocumentUsageRecord.objects.create(
        balance=balance, tenant_id=tenant_id, company=balance.company, company_nit_snapshot=company_nit,
        document_type=document_type, operation_identifier=operation_identifier,
        status=DocumentUsageRecord.Status.SUCCEEDED, quantity=quantity,
        response_reference=response_reference,
        counted_at=timezone.now() if rule.provider_counts_as_consumption else None,
    )
    if record.counted_at:
        # The idempotency lock means this is applied only for the first accepted write.
        if balance.consumed_documents + quantity > balance.quota:
            raise ValidationError("El consumo excedería el saldo del módulo.")
        balance.consumed_documents += quantity
        balance.save(update_fields=["consumed_documents", "updated_at"])
        pool.documents_consumed += quantity
        pool.save(update_fields=["documents_consumed", "updated_at"])
        for threshold in (70, 85, 95):
            if balance.consumed_documents * 100 >= balance.quota * threshold:
                _record_balance_alert(balance, f"usage_{threshold}", threshold)
    return record, created


def require_valid_certificate(*, tenant_id, nit):
    check_provider_transmission_capacity()
    certificate = DigitalCertificateRecord.objects.filter(tenant_id=tenant_id, nit_snapshot=nit, is_current=True).first()
    if certificate is None or not certificate.is_valid_for_transmission:
        raise ValidationError("No se puede transmitir: registra y verifica un certificado vigente para el NIT.")
    return certificate


def get_quota_snapshot(company, *, module=SubscriptionModuleBalance.Module.INVOICING, document_type=""):
    """Devuelve el resumen actual de cupos de documentos para mostrar en alertas de agotamiento."""
    if not company:
        return {
            "total_documents": 0,
            "consumed_documents": 0,
            "committed_documents": 0,
            "available_documents": 0,
            "module": module,
            "document_type": document_type or "",
            "has_active_quota": False,
        }
    now = timezone.now()
    base_qs = SubscriptionModuleBalance.objects.filter(
        company=company,
        tenant_id=company.tenant_id,
        module=module,
    )
    balance = (
        base_qs.filter(
            status=SubscriptionModuleBalance.Status.ACTIVE,
            period_starts_at__lte=now,
            period_ends_at__gt=now,
        )
        .order_by("period_ends_at")
        .first()
    )
    has_active_quota = balance is not None
    if balance is None:
        balance = base_qs.order_by("-period_ends_at", "-id").first()
    if balance is not None:
        total_docs = int(balance.quota or 0)
        consumed_docs = int(balance.consumed_documents or 0)
        committed_docs = int(balance.committed_documents or 0)
        available_docs = max(0, total_docs - consumed_docs - committed_docs) if has_active_quota else 0
        return {
            "total_documents": total_docs,
            "consumed_documents": consumed_docs,
            "committed_documents": committed_docs,
            "available_documents": available_docs,
            "module": module,
            "document_type": document_type or "",
            "has_active_quota": has_active_quota,
        }

    from apps.subscriptions.models import Subscription

    sub = (
        Subscription.objects.filter(tenant_id=company.tenant_id)
        .order_by("-current_period_end", "-id")
        .first()
    )
    if sub is not None and (sub.matias_assigned_documents or sub.matias_consumed_documents):
        total_docs = int(sub.matias_assigned_documents or 0)
        consumed_docs = int(sub.matias_consumed_documents or 0)
        available_docs = max(0, total_docs - consumed_docs)
        return {
            "total_documents": total_docs,
            "consumed_documents": consumed_docs,
            "committed_documents": 0,
            "available_documents": available_docs,
            "module": module,
            "document_type": document_type or "",
            "has_active_quota": False,
        }
    return {
        "total_documents": 0,
        "consumed_documents": 0,
        "committed_documents": 0,
        "available_documents": 0,
        "module": module,
        "document_type": document_type or "",
        "has_active_quota": False,
    }


def quota_error_payload(message, *, code="quota_exhausted", company=None, module=SubscriptionModuleBalance.Module.INVOICING, document_type=""):
    """Construye la respuesta estándar de error por cupo de documentos agotado o no vigente."""
    return {
        "detail": str(message),
        "code": code,
        "quota_exhausted": True,
        "quota_info": get_quota_snapshot(company, module=module, document_type=document_type),
    }
