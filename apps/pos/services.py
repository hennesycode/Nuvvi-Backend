from __future__ import annotations

from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.companies.models import Company
from apps.inventory.models import StorageLocation, Warehouse
from apps.pos.models import PosCashMovement, PosConfig, PosEstablishment, PosRegister, PosShift


class PosError(Exception):
    def __init__(self, message: str, *, code: str = "pos_error", status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def get_or_create_pos_config(company: Company) -> PosConfig:
    cfg, _ = PosConfig.objects.get_or_create(
        company=company,
        environment=company.environment,
        defaults={
            "software_owner_name": company.legal_name,
            "software_company_name": "NUVVI",
            "software_name": "NUVVI POS",
        },
    )
    return cfg


def validate_establishment_inventory(company: Company, warehouse_id, location_id) -> tuple[Warehouse | None, StorageLocation | None]:
    wh = None
    loc = None
    if warehouse_id:
        wh = Warehouse.objects.filter(id=warehouse_id, company=company, is_active=True).first()
        if not wh:
            raise PosError("La bodega seleccionada no pertenece a la empresa o está inactiva.", code="invalid_warehouse")
    if location_id:
        loc = StorageLocation.objects.select_related("warehouse").filter(
            id=location_id, company=company, is_active=True
        ).first()
        if not loc:
            raise PosError("La ubicación seleccionada no pertenece a la empresa o está inactiva.", code="invalid_location")
        if wh and loc.warehouse_id != wh.id:
            raise PosError("La ubicación no pertenece a la bodega seleccionada.", code="location_warehouse_mismatch")
        if not wh:
            wh = loc.warehouse
    return wh, loc


def open_pos_shift(
    *,
    company: Company,
    register_id,
    cashier,
    opening_cash_amount: Decimal,
    opening_notes: str = "",
) -> PosShift:
    if opening_cash_amount < Decimal("0.00"):
        raise PosError("El efectivo inicial de apertura no puede ser negativo.", code="negative_opening_cash")

    with transaction.atomic():
        register = (
            PosRegister.objects.select_for_update()
            .select_related("establishment")
            .filter(id=register_id, company=company, environment=company.environment)
            .first()
        )
        if not register:
            raise PosError("La caja POS no existe en esta empresa y ambiente.", code="register_not_found", status_code=404)
        if not register.is_active or not register.establishment.is_active:
            raise PosError("La caja o su establecimiento están inactivos.", code="register_inactive")

        existing_open = (
            PosShift.objects.select_for_update()
            .filter(register=register, status=PosShift.STATUS_OPEN)
            .first()
        )
        if existing_open:
            raise PosError(
                f"La caja {register.name} ya tiene un turno abierto.",
                code="shift_already_open",
                status_code=409,
            )

        shift = PosShift.objects.create(
            company=company,
            environment=company.environment,
            register=register,
            cashier=cashier,
            status=PosShift.STATUS_OPEN,
            opening_cash_amount=opening_cash_amount,
            expected_cash_amount=opening_cash_amount,
            opening_notes=(opening_notes or "")[:255],
        )
        AuditLog.objects.create(
            actor=cashier,
            tenant=company.tenant,
            action="pos.shift_opened",
            entity="PosShift",
            status="success",
            message=f"Apertura de caja {register.name} ({register.terminal_number}) por $ {opening_cash_amount:,.2f}.",
            metadata={"shift_id": str(shift.id), "register_id": str(register.id)},
        )
        return shift


def register_shift_cash_movement(
    *,
    company: Company,
    shift_id,
    movement_type: str,
    amount: Decimal,
    reason: str,
    actor,
) -> PosCashMovement:
    if movement_type not in {PosCashMovement.TYPE_CASH_IN, PosCashMovement.TYPE_CASH_OUT}:
        raise PosError("Tipo de movimiento de caja inválido.", code="invalid_movement_type")
    if amount <= Decimal("0.00"):
        raise PosError("El monto del movimiento debe ser mayor a cero.", code="invalid_amount")
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise PosError("Indica el motivo del movimiento de efectivo.", code="reason_required")

    with transaction.atomic():
        shift = (
            PosShift.objects.select_for_update()
            .select_related("register")
            .filter(id=shift_id, company=company, environment=company.environment)
            .first()
        )
        if not shift:
            raise PosError("Turno POS no encontrado.", code="shift_not_found", status_code=404)
        if shift.status != PosShift.STATUS_OPEN:
            raise PosError("Solo puedes registrar movimientos en un turno abierto.", code="shift_closed", status_code=409)

        if movement_type == PosCashMovement.TYPE_CASH_OUT and shift.expected_cash_amount - amount < Decimal("0.00"):
            raise PosError("Efectivo esperado insuficiente en caja para realizar este retiro.", code="insufficient_cash")

        mv = PosCashMovement.objects.create(
            company=company,
            shift=shift,
            movement_type=movement_type,
            amount=amount,
            reason=clean_reason[:255],
            created_by=actor,
        )
        delta = amount if movement_type == PosCashMovement.TYPE_CASH_IN else -amount
        shift.expected_cash_amount = shift.expected_cash_amount + delta
        shift.save(update_fields=["expected_cash_amount"])

        AuditLog.objects.create(
            actor=actor,
            tenant=company.tenant,
            action=f"pos.{movement_type}",
            entity="PosCashMovement",
            status="info",
            message=f"{mv.get_movement_type_display()} en {shift.register.name}: $ {amount:,.2f} ({clean_reason}).",
            metadata={"shift_id": str(shift.id), "movement_id": str(mv.id)},
        )
        return mv


def close_pos_shift(
    *,
    company: Company,
    shift_id,
    counted_cash_amount: Decimal,
    closing_notes: str = "",
    actor,
) -> PosShift:
    if counted_cash_amount < Decimal("0.00"):
        raise PosError("El efectivo contado no puede ser negativo.", code="negative_counted_cash")

    with transaction.atomic():
        shift = (
            PosShift.objects.select_for_update()
            .select_related("register")
            .filter(id=shift_id, company=company, environment=company.environment)
            .first()
        )
        if not shift:
            raise PosError("Turno POS no encontrado.", code="shift_not_found", status_code=404)
        if shift.status != PosShift.STATUS_OPEN:
            raise PosError("El turno ya se encuentra cerrado.", code="shift_already_closed", status_code=409)

        shift.status = PosShift.STATUS_CLOSED
        shift.closed_at = timezone.now()
        shift.counted_cash_amount = counted_cash_amount
        shift.cash_difference = counted_cash_amount - shift.expected_cash_amount
        shift.closing_notes = (closing_notes or "")[:255]
        shift.save(
            update_fields=[
                "status",
                "closed_at",
                "counted_cash_amount",
                "cash_difference",
                "closing_notes",
            ]
        )
        AuditLog.objects.create(
            actor=actor,
            tenant=company.tenant,
            action="pos.shift_closed",
            entity="PosShift",
            status="success",
            message=(
                f"Cierre de caja {shift.register.name}: esperado $ {shift.expected_cash_amount:,.2f}, "
                f"contado $ {counted_cash_amount:,.2f}, diferencia $ {shift.cash_difference:,.2f}."
            ),
            metadata={"shift_id": str(shift.id), "cash_difference": str(shift.cash_difference)},
        )
        return shift
