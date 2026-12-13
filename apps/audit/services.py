import logging

from django.db import transaction

from .models import AuditLog

logger = logging.getLogger("django")


def get_client_ip(request):
    if not request:
        return None
    x_forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if x_forwarded:
        return x_forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


def _normalize_entity_id(entity_id, metadata):
    if entity_id is None or isinstance(entity_id, bool):
        return None, metadata
    if isinstance(entity_id, int):
        return (entity_id if entity_id >= 0 else None), metadata
    raw = str(entity_id).strip()
    if raw.isdigit():
        return int(raw), metadata
    merged = dict(metadata or {})
    if raw:
        merged.setdefault("entity_uuid", raw)
    return None, merged


def _resolve_user_tenant(user, request=None):
    if not user or not getattr(user, "is_authenticated", False):
        return None
    if getattr(user, "is_staff", False) or getattr(user, "is_superuser", False):
        return None

    from apps.companies.models import Company

    owned_qs = user.owned_companies.filter(archived_at__isnull=True, tenant__isnull=False)
    membership_qs = user.tenant_memberships.filter(is_active=True)

    # Prefer explicit company_id from request if authorized for this user
    if request is not None:
        company_id = (
            request.query_params.get("company_id")
            if hasattr(request, "query_params")
            else request.GET.get("company_id")
        ) or request.META.get("HTTP_X_COMPANY_ID")
        if company_id:
            explicit = (
                Company.objects.filter(pk=company_id, archived_at__isnull=True, tenant__isnull=False)
                .filter(pk__in=owned_qs.values_list("pk", flat=True))
                .first()
            )
            if not explicit:
                explicit = Company.objects.filter(
                    pk=company_id,
                    archived_at__isnull=True,
                    tenant_id__in=membership_qs.values_list("tenant_id", flat=True),
                ).first()
            return explicit.tenant if explicit else None

    tenant_ids = set(owned_qs.values_list("tenant_id", flat=True))
    tenant_ids.update(membership_qs.values_list("tenant_id", flat=True))
    # Never guess an arbitrary tenant when a user belongs to multiple companies
    if len(tenant_ids) != 1:
        return None
    only_id = next(iter(tenant_ids))
    return only_id


def write_audit_log(*, request=None, actor=None, tenant=None, action, entity, entity_id=None, status=AuditLog.STATUS_SUCCESS, message="", error_message="", metadata=None):
    try:
        user = actor
        if user is None and request is not None and getattr(request, "user", None) and request.user.is_authenticated:
            user = request.user

        resolved_tenant = tenant if tenant is not None else _resolve_user_tenant(user, request=request)
        numeric_entity_id, safe_metadata = _normalize_entity_id(entity_id, metadata)

        with transaction.atomic():
            create_kwargs = {
                "actor": user,
                "action": action,
                "entity": entity,
                "entity_id": numeric_entity_id,
                "status": status,
                "message": message[:255] if message else "",
                "error_message": str(error_message) if error_message else "",
                "request_method": getattr(request, "method", "") if request else "",
                "request_path": getattr(request, "path", "")[:255] if request else "",
                "ip_address": get_client_ip(request),
                "metadata": safe_metadata or {},
            }
            if isinstance(resolved_tenant, int):
                create_kwargs["tenant_id"] = resolved_tenant
            else:
                create_kwargs["tenant"] = resolved_tenant
            return AuditLog.objects.create(**create_kwargs)
    except Exception as exc:
        logger.warning("AUDIT: no se pudo registrar actividad: %s", exc)
        return None
