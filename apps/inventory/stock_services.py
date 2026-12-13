"""Libro de stock: confirmación, traslados y reversión serializados por tenant."""
import hashlib
import json
from decimal import Decimal

from django.db import transaction
from django.db.models import Max, Sum
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError

from apps.tenants.models import Tenant
from .models import ProductVariant, StorageLocation, StockBalance, StockMovement, StockMovementLine


class IdempotencyConflict(APIException):
    status_code = 409
    default_detail = "La clave de idempotencia ya fue usada con otro contenido."
    default_code = "idempotency_conflict"


def _payload_hash(canonical: dict) -> str:
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _location(company, location_id):
    location = (
        StorageLocation.objects.select_related("warehouse").filter(pk=location_id, company=company).first()
    )
    if not location:
        raise ValidationError({"location": "La ubicación no pertenece a la empresa."})
    return location


def _require_active_location(location, field):
    if (
        not location.is_active
        or not location.warehouse.is_active
        or location.warehouse.company_id != location.company_id
    ):
        raise ValidationError({field: "El almacén y la ubicación deben estar activos."})


@transaction.atomic
def create_draft(*, company, actor, data):
    Tenant.objects.select_for_update().get(pk=company.tenant_id)
    if data["movement_type"] == StockMovement.TRANSFER:
        raise ValidationError({"movement_type": "Usa la operación de traslados."})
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
    payload_hash = _payload_hash(canonical)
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
    direction = (
        StockMovementLine.DIRECTION_OUT
        if data["movement_type"] == StockMovement.OUT
        else StockMovementLine.DIRECTION_IN
    )
    for line in lines:
        StockMovementLine.objects.create(
            movement=movement, variant_id=line["variant"], location_id=line["location"],
            quantity=line["quantity"], direction=direction,
        )
    return movement


@transaction.atomic
def create_transfer_draft(*, company, actor, data):
    """Crea un borrador de traslado con una salida en origen y una entrada en destino."""
    Tenant.objects.select_for_update().get(pk=company.tenant_id)
    source = _location(company, data["source_location"])
    destination = _location(company, data["destination_location"])
    if source.pk == destination.pk:
        raise ValidationError({"destination_location": "El destino debe ser distinto del origen."})
    _require_active_location(source, "source_location")
    _require_active_location(destination, "destination_location")

    canonical = {
        "movement_type": StockMovement.TRANSFER,
        "source_location": source.pk,
        "destination_location": destination.pk,
        "reason": data["reason"],
        "reference": data.get("reference", ""),
        "observations": data.get("observations", ""),
        "lines": sorted(
            [
                {"variant": int(line["variant"]), "quantity": format(line["quantity"], "f")}
                for line in data["lines"]
            ],
            key=lambda line: line["variant"],
        ),
    }
    payload_hash = _payload_hash(canonical)
    key = data["idempotency_key"]
    existing = StockMovement.objects.filter(company=company, idempotency_key=key).first()
    if existing:
        if existing.payload_hash != payload_hash:
            raise IdempotencyConflict()
        return existing

    seen = set()
    variants = {}
    for line in data["lines"]:
        variant_id = int(line["variant"])
        if variant_id in seen:
            raise ValidationError({"lines": "No repitas la misma variante en un traslado."})
        seen.add(variant_id)
        variant = ProductVariant.objects.select_related("product").filter(pk=variant_id, company=company).first()
        if not variant or not variant.is_active or not variant.product.is_active:
            raise ValidationError({"lines": "La variante debe existir y estar activa en la empresa."})
        variants[variant_id] = variant

    movement = StockMovement.objects.create(
        company=company,
        created_by=actor,
        movement_type=StockMovement.TRANSFER,
        reason=data["reason"],
        reference=data.get("reference", ""),
        observations=data.get("observations", ""),
        source_location=source,
        destination_location=destination,
        idempotency_key=key,
        payload_hash=payload_hash,
    )
    for line in data["lines"]:
        quantity = line["quantity"]
        StockMovementLine.objects.create(
            movement=movement, variant_id=int(line["variant"]), location=source,
            quantity=quantity, direction=StockMovementLine.DIRECTION_OUT,
        )
        StockMovementLine.objects.create(
            movement=movement, variant_id=int(line["variant"]), location=destination,
            quantity=quantity, direction=StockMovementLine.DIRECTION_IN,
        )
    return movement


@transaction.atomic
def confirm(*, company, tenant, movement_id, actor, audit):
    if company.tenant_id != tenant.pk:
        raise ValidationError({"detail": "Empresa inválida."})
    Tenant.objects.select_for_update().get(pk=tenant.pk)
    movement = StockMovement.objects.select_for_update().get(pk=movement_id, company=company)
    if movement.status != StockMovement.DRAFT:
        raise ValidationError({"detail": "Solo se confirma un borrador."})
    if movement.movement_type == StockMovement.TRANSFER:
        if not movement.source_location_id or not movement.destination_location_id:
            raise ValidationError({"detail": "El traslado requiere origen y destino."})
        if movement.source_location_id == movement.destination_location_id:
            raise ValidationError({"destination_location": "El destino debe ser distinto del origen."})
        _require_active_location(movement.source_location, "source_location")
        _require_active_location(movement.destination_location, "destination_location")

    lines = list(
        movement.lines.select_related("variant__product__unit", "location__warehouse").order_by(
            "variant_id", "location_id"
        )
    )
    if not lines:
        raise ValidationError({"lines": "El movimiento requiere líneas."})

    transfer_totals: dict[int, Decimal] = {}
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
        balance, _ = StockBalance.objects.select_for_update().get_or_create(
            company=company, variant=variant, location=location, defaults={"quantity": Decimal("0")}
        )
        if movement.movement_type == StockMovement.INITIAL and StockMovementLine.objects.filter(
            movement__company=company, movement__status__in=[StockMovement.CONFIRMED, StockMovement.REVERSED],
            variant=variant, location=location,
        ).exists():
            raise ValidationError({"lines": "El saldo inicial solo se permite antes de cualquier movimiento."})
        direction = -1 if line.direction == StockMovementLine.DIRECTION_OUT else 1
        result = balance.quantity + direction * line.quantity
        if direction < 0 and result >= 0:
            from apps.invoicing.models import StockReservation

            reserved = (
                StockReservation.objects.filter(
                    company=company,
                    variant=variant,
                    location=location,
                    status=StockReservation.STATUS_ACTIVE,
                ).aggregate(total=Sum("quantity"))["total"]
                or Decimal("0")
            )
            if result < reserved:
                raise ValidationError({"lines": "El movimiento afectaría existencias reservadas por facturación."})
        if result < 0:
            raise ValidationError({"lines": "El movimiento dejaría existencias negativas."})
        line.balance_before = balance.quantity
        balance.quantity = result
        balance.save(update_fields=["quantity", "updated_at"])
        line.balance_after = result
        line.save(update_fields=["balance_before", "balance_after"])
        if movement.movement_type == StockMovement.TRANSFER:
            transfer_totals[variant.pk] = transfer_totals.get(variant.pk, Decimal("0")) + direction * line.quantity

    if movement.movement_type == StockMovement.TRANSFER and any(total != 0 for total in transfer_totals.values()):
        raise ValidationError({"lines": "El traslado debe conservar el inventario total."})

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
    reversal = StockMovement.objects.create(
        company=company, created_by=actor, movement_type=StockMovement.REVERSAL,
        reason=reason, reversal_of=original,
    )
    for line in original.lines.all():
        direction = (
            StockMovementLine.DIRECTION_IN
            if line.direction == StockMovementLine.DIRECTION_OUT
            else StockMovementLine.DIRECTION_OUT
        )
        StockMovementLine.objects.create(
            movement=reversal, variant_id=line.variant_id, location_id=line.location_id,
            quantity=line.quantity, direction=direction,
        )
    reversal = confirm(company=company, tenant=tenant, movement_id=reversal.pk, actor=actor, audit=audit)
    original.status = StockMovement.REVERSED
    original.save(update_fields=["status"])
    return reversal
