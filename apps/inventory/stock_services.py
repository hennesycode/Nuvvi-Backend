"""Libro de stock: confirmación y reversión serializadas por tenant."""
import hashlib
import json
from decimal import Decimal

from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError

from apps.tenants.models import Tenant
from .models import ProductVariant, StorageLocation, StockBalance, StockMovement, StockMovementLine


class IdempotencyConflict(APIException):
    status_code = 409
    default_detail = "La clave de idempotencia ya fue usada con otro contenido."
    default_code = "idempotency_conflict"


@transaction.atomic
def create_draft(*, company, actor, data):
    Tenant.objects.select_for_update().get(pk=company.tenant_id)
    canonical = {
        "movement_type": data["movement_type"],
        "reason": data["reason"],
        "reference": data.get("reference", ""),
        "observations": data.get("observations", ""),
        "lines": sorted(
            [
                {
                    "variant": int(line["variant"]),
                    "location": int(line["location"]),
                    "quantity": format(line["quantity"], "f"),
                }
                for line in data["lines"]
            ],
            key=lambda line: (line["variant"], line["location"]),
        ),
    }
    payload_hash = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    key = data["idempotency_key"]
    existing = StockMovement.objects.filter(company=company, idempotency_key=key).first()
    if existing:
        if existing.payload_hash != payload_hash:
            raise IdempotencyConflict()
        return existing
    pairs = set()
    lines = data["lines"]
    for line in lines:
        pair = (line["variant"], line["location"])
        if pair in pairs:
            raise ValidationError({"lines": "No repitas variante y ubicación."})
        pairs.add(pair)
        variant = ProductVariant.objects.filter(pk=pair[0], company=company).first()
        location = StorageLocation.objects.filter(pk=pair[1], company=company).first()
        if not variant or not location:
            raise ValidationError({"lines": "La variante o ubicación no pertenece a la empresa."})
    movement = StockMovement.objects.create(
        company=company, created_by=actor, movement_type=data["movement_type"],
        reason=data["reason"], reference=data.get("reference", ""),
        observations=data.get("observations", ""), idempotency_key=key,
        payload_hash=payload_hash,
    )
    for line in lines:
        StockMovementLine.objects.create(movement=movement, variant_id=line["variant"], location_id=line["location"], quantity=line["quantity"])
    return movement


@transaction.atomic
def confirm(*, company, tenant, movement_id, actor, audit):
    if company.tenant_id != tenant.pk:
        raise ValidationError({"detail": "Empresa inválida."})
    Tenant.objects.select_for_update().get(pk=tenant.pk)
    movement = StockMovement.objects.select_for_update().get(pk=movement_id, company=company)
    if movement.status != StockMovement.DRAFT:
        raise ValidationError({"detail": "Solo se confirma un borrador."})
    lines = list(movement.lines.select_related("variant__product__unit", "location__warehouse").order_by("variant_id", "location_id"))
    if not lines:
        raise ValidationError({"lines": "El movimiento requiere líneas."})
    direction = -1 if movement.movement_type == StockMovement.OUT else 1
    if movement.movement_type == StockMovement.REVERSAL:
        direction = 1 if movement.reversal_of.movement_type == StockMovement.OUT else -1
    for line in lines:
        variant, location = line.variant, line.location
        if (variant.company_id != company.pk or variant.product.company_id != company.pk or
                location.company_id != company.pk or location.warehouse.company_id != company.pk):
            raise ValidationError({"lines": "Referencia de otra empresa."})
        unit = variant.product.unit
        precision = unit.quantity_precision if unit else 3
        if unit and unit.company_id != company.pk:
            raise ValidationError({"lines": "Unidad de otra empresa."})
        if movement.movement_type != StockMovement.REVERSAL and line.quantity != line.quantity.quantize(Decimal(1).scaleb(-precision)):
            raise ValidationError({"lines": "La cantidad excede la precisión de la unidad."})
        if movement.movement_type != StockMovement.REVERSAL and not (variant.is_active and variant.product.is_active and location.is_active and location.warehouse.is_active):
            raise ValidationError({"lines": "Producto, variante, almacén y ubicación deben estar activos."})
        balance, _ = StockBalance.objects.select_for_update().get_or_create(company=company, variant=variant, location=location, defaults={"quantity": Decimal("0")})
        if movement.movement_type == StockMovement.INITIAL and StockMovementLine.objects.filter(
            movement__company=company, movement__status__in=[StockMovement.CONFIRMED, StockMovement.REVERSED],
            variant=variant, location=location,
        ).exists():
            raise ValidationError({"lines": "El saldo inicial solo se permite antes de cualquier movimiento."})
        result = balance.quantity + direction * line.quantity
        if result < 0:
            raise ValidationError({"lines": "El movimiento dejaría existencias negativas."})
        line.balance_before = balance.quantity
        balance.quantity = result
        balance.save(update_fields=["quantity", "updated_at"])
        line.balance_after = result
        line.save(update_fields=["balance_before", "balance_after"])
    movement.sequence = (StockMovement.objects.filter(company=company).aggregate(value=Max("sequence"))["value"] or 0) + 1
    movement.confirmed_at = timezone.now()
    movement.confirmed_by = actor
    movement.status = StockMovement.CONFIRMED
    movement.save(update_fields=["sequence", "confirmed_at", "confirmed_by", "status"])
    audit(movement)
    return movement


@transaction.atomic
def reverse(*, company, tenant, actor, movement_id, reason, audit):
    Tenant.objects.select_for_update().get(pk=tenant.pk)
    original = StockMovement.objects.select_for_update().get(pk=movement_id, company=company)
    if original.status != StockMovement.CONFIRMED or original.movement_type == StockMovement.REVERSAL:
        raise ValidationError({"detail": "Solo se revierte una confirmación no revertida."})
    reversal = StockMovement.objects.create(company=company, created_by=actor, movement_type=StockMovement.REVERSAL, reason=reason, reversal_of=original)
    for line in original.lines.all():
        StockMovementLine.objects.create(movement=reversal, variant_id=line.variant_id, location_id=line.location_id, quantity=line.quantity)
    reversal = confirm(company=company, tenant=tenant, movement_id=reversal.pk, actor=actor, audit=audit)
    original.status = StockMovement.REVERSED
    original.save(update_fields=["status"])
    return reversal
