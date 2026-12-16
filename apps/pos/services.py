from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import uuid

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.companies.models import Company
from apps.inventory.models import StorageLocation, Warehouse
from apps.pos.models import (
    PosCashMovement,
    PosConfig,
    PosEstablishment,
    PosRefund,
    PosRegister,
    PosSale,
    PosSalePayment,
    PosShift,
)
from apps.tenants.models import TenantUser

DEFAULT_COP_DENOMINATIONS = [100000, 50000, 20000, 10000, 5000, 2000, 1000, 500, 200, 100, 50]


class PosError(Exception):
    def __init__(self, message: str, *, code: str = "pos_error", status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def get_or_create_pos_config(company: Company) -> PosConfig:
    cfg, created = PosConfig.objects.get_or_create(
        company=company,
        environment=company.environment,
        defaults={
            "software_owner_name": company.legal_name,
            "software_company_name": "NUVVI",
            "software_name": "NUVVI POS",
            "cash_denominations": DEFAULT_COP_DENOMINATIONS,
        },
    )
    if not created and not cfg.cash_denominations:
        cfg.cash_denominations = DEFAULT_COP_DENOMINATIONS
        cfg.save(update_fields=["cash_denominations"])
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
            .filter(register=register, status__in=[PosShift.STATUS_OPEN, PosShift.STATUS_CLOSING])
            .first()
        )
        if existing_open:
            raise PosError(
                f"La caja {register.name} ya tiene un turno abierto o en cierre.",
                code="shift_already_open",
                status_code=409,
            )

        seq = PosShift.objects.filter(company=company, environment=company.environment).count() + 1
        shift_number = f"TRN-{seq:06d}"
        while PosShift.objects.filter(company=company, environment=company.environment, shift_number=shift_number).exists():
            seq += 1
            shift_number = f"TRN-{seq:06d}"

        shift = PosShift.objects.create(
            company=company,
            environment=company.environment,
            shift_number=shift_number,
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


def reconcile_shift_cash(shift: PosShift) -> dict:
    """Reconstruye el efectivo esperado desde operaciones reales sin alterar saldos históricos."""
    shift.refresh_from_db(fields=["opening_cash_amount", "expected_cash_amount"])
    q2 = lambda v: Decimal(str(v or "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    opening = q2(shift.opening_cash_amount)
    cash_sales_net = q2(
        PosSalePayment.objects.filter(
            shift=shift, status=PosSalePayment.STATUS_REGISTERED, affects_cash_drawer=True
        ).aggregate(t=Sum("applied_amount"))["t"]
        or 0
    )
    cash_refunds = q2(
        PosRefund.objects.filter(
            shift=shift, status=PosRefund.STATUS_COMPLETED, affects_cash_drawer=True
        ).aggregate(t=Sum("amount"))["t"]
        or 0
    )
    mvs = shift.cash_movements.all()
    cash_in = q2(sum((m.amount for m in mvs if m.movement_type == PosCashMovement.TYPE_CASH_IN), Decimal("0.00")))
    adj_in = q2(sum((m.amount for m in mvs if m.movement_type == PosCashMovement.TYPE_ADJ_IN), Decimal("0.00")))
    cash_out = q2(sum((m.amount for m in mvs if m.movement_type == PosCashMovement.TYPE_CASH_OUT), Decimal("0.00")))
    security_drop = q2(sum((m.amount for m in mvs if m.movement_type == PosCashMovement.TYPE_SECURITY_DROP), Decimal("0.00")))
    adj_out = q2(sum((m.amount for m in mvs if m.movement_type == PosCashMovement.TYPE_ADJ_OUT), Decimal("0.00")))
    handover = q2(sum((m.amount for m in mvs if m.movement_type == PosCashMovement.TYPE_HANDOVER), Decimal("0.00")))

    reconstructed = q2(
        opening + cash_sales_net + cash_in + adj_in - cash_out - security_drop - adj_out - handover - cash_refunds
    )
    stored = q2(shift.expected_cash_amount)
    mismatch = abs(reconstructed - stored) > Decimal("0.01")
    return {
        "opening_cash_amount": opening,
        "cash_sales_net": cash_sales_net,
        "cash_in": cash_in,
        "adj_in": adj_in,
        "cash_out": cash_out,
        "security_drop": security_drop,
        "adj_out": adj_out,
        "handover": handover,
        "cash_refunds": cash_refunds,
        "stored_expected_cash": stored,
        "reconstructed_expected_cash": reconstructed,
        "integrity_mismatch": mismatch,
        "integrity_delta": q2(stored - reconstructed),
    }


def register_shift_cash_movement(
    *,
    company: Company,
    shift_id,
    movement_type: str,
    amount: Decimal,
    reason: str,
    actor,
    reference: str = "",
    authorized_by=None,
) -> PosCashMovement:
    inflow_types = {PosCashMovement.TYPE_CASH_IN, PosCashMovement.TYPE_ADJ_IN}
    outflow_types = {
        PosCashMovement.TYPE_CASH_OUT,
        PosCashMovement.TYPE_SECURITY_DROP,
        PosCashMovement.TYPE_ADJ_OUT,
        PosCashMovement.TYPE_HANDOVER,
    }
    if movement_type not in (inflow_types | outflow_types):
        raise PosError("Tipo de movimiento de caja inválido.", code="invalid_movement_type")
    if amount <= Decimal("0.00"):
        raise PosError("El monto del movimiento debe ser mayor a cero.", code="invalid_amount")
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise PosError("Indica el motivo del movimiento de efectivo.", code="reason_required")

    if movement_type in {PosCashMovement.TYPE_ADJ_IN, PosCashMovement.TYPE_ADJ_OUT}:
        sup = authorized_by or actor
        is_sup = TenantUser.objects.filter(
            tenant=company.tenant, user=sup, is_active=True, role__in=[TenantUser.Role.OWNER, TenantUser.Role.ADMIN]
        ).exists()
        if not is_sup and not getattr(sup, "is_superuser", False):
            raise PosError("Solo un administrador o supervisor puede autorizar ajustes de efectivo.", code="supervisor_required", status_code=403)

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

        if movement_type in outflow_types and shift.expected_cash_amount - amount < Decimal("0.00"):
            raise PosError("Efectivo esperado insuficiente en caja para realizar este retiro.", code="insufficient_cash")

        mv = PosCashMovement.objects.create(
            company=company,
            shift=shift,
            movement_type=movement_type,
            amount=amount,
            reason=clean_reason[:255],
            reference=(reference or "")[:120],
            authorized_by=authorized_by,
            created_by=actor,
        )
        delta = amount if movement_type in inflow_types else -amount
        shift.expected_cash_amount = shift.expected_cash_amount + delta
        shift.save(update_fields=["expected_cash_amount"])

        AuditLog.objects.create(
            actor=actor,
            tenant=company.tenant,
            action=f"pos.{movement_type}",
            entity="PosCashMovement",
            status="info",
            message=f"{mv.get_movement_type_display()} en {shift.register.name}: $ {amount:,.2f} ({clean_reason}).",
            metadata={"shift_id": str(shift.id), "movement_id": str(mv.id), "reference": mv.reference},
        )
        return mv


def close_pos_shift(
    *,
    company: Company,
    shift_id,
    counted_cash_amount: Decimal | None = None,
    denomination_counts: dict | None = None,
    closing_notes: str = "",
    difference_reason: str = "",
    cash_delivered_amount: Decimal | None = None,
    cash_kept_in_drawer: Decimal | None = None,
    next_shift_base_amount: Decimal | None = None,
    closing_idempotency_key: str | None = None,
    authorized_by=None,
    actor=None,
) -> PosShift:
    cfg = get_or_create_pos_config(company)
    idem_uuid = None
    if closing_idempotency_key:
        try:
            idem_uuid = uuid.UUID(str(closing_idempotency_key))
        except Exception:
            raise PosError("Identificador de cierre inválido.", code="invalid_idempotency_key")
        existing = PosShift.objects.filter(company=company, closing_idempotency_key=idem_uuid, status=PosShift.STATUS_CLOSED).first()
        if existing:
            return existing

    clean_denoms: dict[str, int] = {}
    if denomination_counts and isinstance(denomination_counts, dict):
        allowed = {str(int(d)) for d in (cfg.cash_denominations or DEFAULT_COP_DENOMINATIONS)}
        total_from_denoms = Decimal("0.00")
        for k, v in denomination_counts.items():
            sk = str(int(k)) if str(k).isdigit() else str(k)
            if sk not in allowed:
                raise PosError(f"Denominación no permitida: {k}.", code="invalid_denomination")
            cnt = int(v or 0)
            if cnt < 0:
                raise PosError("Las cantidades por denominación no pueden ser negativas.", code="negative_denomination")
            clean_denoms[sk] = cnt
            total_from_denoms += Decimal(sk) * cnt
        counted = total_from_denoms.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    elif counted_cash_amount is not None:
        counted = Decimal(str(counted_cash_amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    else:
        raise PosError("Debes ingresar el efectivo contado o el conteo por denominación.", code="counted_cash_required")

    if counted < Decimal("0.00"):
        raise PosError("El efectivo contado no puede ser negativo.", code="negative_counted_cash")

    delivered = Decimal(str(cash_delivered_amount or "0.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    kept = Decimal(str(cash_kept_in_drawer or "0.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    next_base = Decimal(str(next_shift_base_amount or "0.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if delivered < 0 or kept < 0 or next_base < 0:
        raise PosError("Los valores de entrega y base del turno no pueden ser negativos.", code="negative_handover")
    if (delivered > 0 or kept > 0) and abs((delivered + kept) - counted) > Decimal("0.01"):
        raise PosError(
            "La suma del efectivo entregado y el efectivo que queda en caja debe coincidir con el efectivo contado.",
            code="handover_mismatch",
        )
    if next_base > kept and kept > 0:
        raise PosError("La base del siguiente turno no puede superar el efectivo que queda en caja.", code="invalid_next_base")

    with transaction.atomic():
        shift = (
            PosShift.objects.select_for_update()
            .select_related("register", "register__establishment")
            .filter(id=shift_id, company=company, environment=company.environment)
            .first()
        )
        if not shift:
            raise PosError("Turno POS no encontrado.", code="shift_not_found", status_code=404)
        if shift.status == PosShift.STATUS_CLOSED:
            raise PosError("El turno ya se encuentra cerrado.", code="shift_already_closed", status_code=409)

        # Marcar brevemente en cierre para bloquear nuevas ventas concurrentes
        shift.status = PosShift.STATUS_CLOSING
        shift.save(update_fields=["status"])

        recon = reconcile_shift_cash(shift)
        expected = recon["reconstructed_expected_cash"]
        diff = (counted - expected).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        tolerance = cfg.cash_difference_tolerance or Decimal("0.00")
        has_diff = abs(diff) > tolerance

        clean_diff_reason = (difference_reason or closing_notes or "").strip()
        if has_diff:
            if not clean_diff_reason:
                raise PosError("Debes explicar el motivo de la diferencia en el arqueo.", code="difference_reason_required")
            if cfg.require_supervisor_for_difference:
                sup = authorized_by or actor
                is_sup = sup and (
                    getattr(sup, "is_superuser", False)
                    or TenantUser.objects.filter(
                        tenant=company.tenant, user=sup, is_active=True, role__in=[TenantUser.Role.OWNER, TenantUser.Role.ADMIN]
                    ).exists()
                )
                if not is_sup:
                    raise PosError(
                        "La diferencia supera la tolerancia y requiere autorización de un supervisor o administrador.",
                        code="supervisor_authorization_required",
                        status_code=403,
                    )

        pending_fiscal = PosSale.objects.filter(
            shift=shift,
            commercial_status=PosSale.COMMERCIAL_CONFIRMED,
            fiscal_status__in=[PosSale.FISCAL_PENDING, PosSale.FISCAL_PROCESSING, PosSale.FISCAL_UNCERTAIN, PosSale.FISCAL_REJECTED],
        ).count()

        shift.status = PosShift.STATUS_CLOSED
        shift.closed_at = timezone.now()
        shift.closing_idempotency_key = idem_uuid
        shift.reconciled_expected_cash = expected
        shift.cash_discrepancy_detected = recon["integrity_mismatch"]
        shift.counted_cash_amount = counted
        shift.cash_difference = diff
        shift.cash_delivered_amount = delivered
        shift.cash_kept_in_drawer = kept
        shift.next_shift_base_amount = next_base
        shift.denomination_counts = clean_denoms
        shift.closing_notes = (closing_notes or "")[:255]
        shift.difference_reason = clean_diff_reason[:255]
        shift.authorized_by = authorized_by or (actor if has_diff else None)
        shift.pending_fiscal_count_at_close = pending_fiscal
        shift.save()

        AuditLog.objects.create(
            actor=actor,
            tenant=company.tenant,
            action="pos.shift_closed",
            entity="PosShift",
            status="warning" if has_diff else "success",
            message=(
                f"Cierre de caja {shift.shift_number or shift.register.name}: esperado $ {expected:,.2f}, "
                f"contado $ {counted:,.2f}, diferencia $ {diff:,.2f}."
            ),
            metadata={
                "shift_id": str(shift.id),
                "cash_difference": str(diff),
                "pending_fiscal": pending_fiscal,
                "integrity_mismatch": recon["integrity_mismatch"],
            },
        )
        return shift
