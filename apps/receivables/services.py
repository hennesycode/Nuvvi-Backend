from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from zoneinfo import ZoneInfo
import uuid

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.companies.models import Company
from apps.dian.payment_means import DIAN_PAYMENT_MEANS_NAMES, PRIORITY_PAYMENT_MEANS, resolve_payment_mean_name
from apps.invoicing.models import ElectronicNote, SalesInvoice, SalesInvoicePayment
from apps.receivables.models import (
    CustomerPayment,
    PaymentApplication,
    ReceivableAccount,
    ReceivableAdjustment,
    ReceivableReversal,
    ReceivableSyncIssue,
)

logger = logging.getLogger(__name__)

Q2 = Decimal("0.01")
ZERO = Decimal("0.00")
BOGOTA_TZ = ZoneInfo("America/Bogota")


def bogota_now() -> datetime:
    """Fecha y hora actual en zona horaria de negocio America/Bogota."""
    return timezone.localtime(timezone.now(), BOGOTA_TZ)


def bogota_today() -> date:
    """Fecha de negocio actual en Colombia (America/Bogota), independiente de TZ del proceso."""
    return bogota_now().date()


def to_bogota_date(value: date | datetime | None) -> date:
    """Convierte un timestamp UTC/aware (o date puro) a la fecha de calendario en America/Bogota."""
    if value is None:
        return bogota_today()
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    dt = value
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return timezone.localtime(dt, BOGOTA_TZ).date()

SYNC_APPLIED = "applied"
SYNC_ALREADY_APPLIED = "already_applied"
SYNC_NOT_APPLICABLE = "not_applicable"
SYNC_PENDING_DEPENDENCY = "pending_dependency"


@dataclass(frozen=True)
class ReceivableSyncOutcome:
    """Resultado explícito de sincronización hacia cartera (sin usar None ambiguo)."""

    status: str
    reason: str = ""
    account: ReceivableAccount | None = None
    adjustment: ReceivableAdjustment | None = None
    applied_pending: tuple[dict[str, Any], ...] = ()


def _safe_uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value or "").strip())
    except (ValueError, TypeError, AttributeError):
        return None


class ReceivableError(Exception):
    def __init__(self, message: str, *, code: str = "receivable_error", status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def q2(value: Any) -> Decimal:
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ReceivableError("El valor numérico ingresado no es válido.", code="invalid_amount", status_code=400) from exc
    if dec.is_nan() or dec.is_infinite():
        raise ReceivableError("El valor numérico ingresado no es válido.", code="invalid_amount", status_code=400)
    return dec.quantize(Q2, rounding=ROUND_HALF_UP)


def _audit(company: Company, actor, action: str, entity: str, entity_id: str, message: str, metadata: dict[str, Any]):
    AuditLog.objects.create(
        actor=actor,
        tenant=company.tenant,
        action=action,
        entity=entity,
        status=AuditLog.STATUS_SUCCESS,
        message=message[:255],
        metadata={"company_id": str(company.id), "environment": company.environment, "entity_id": entity_id, **metadata},
    )


def get_payment_means_options() -> list[dict[str, Any]]:
    """Lista ordenada y legible de medios de pago (sin exponer IDs numéricos en la etiqueta)."""
    seen: set[int] = set()
    options: list[dict[str, Any]] = []
    for code in PRIORITY_PAYMENT_MEANS:
        key = str(code)
        if key in DIAN_PAYMENT_MEANS_NAMES:
            options.append({"value": code, "label": DIAN_PAYMENT_MEANS_NAMES[key]})
            seen.add(code)
    for key, label in sorted(DIAN_PAYMENT_MEANS_NAMES.items(), key=lambda x: x[1]):
        if key.isdigit() and int(key) not in seen:
            options.append({"value": int(key), "label": label})
    return options


def compute_effective_status(account: ReceivableAccount, *, as_of: date | None = None) -> str:
    if account.status == ReceivableAccount.STATUS_CANCELLED:
        return ReceivableAccount.STATUS_CANCELLED
    today = as_of or bogota_today()
    if account.balance_due <= ZERO:
        return ReceivableAccount.STATUS_PAID
    if account.due_date and account.due_date < today:
        return ReceivableAccount.STATUS_OVERDUE
    if account.paid_total > ZERO or account.credit_adjustments_total > ZERO:
        return ReceivableAccount.STATUS_PARTIAL
    return ReceivableAccount.STATUS_PENDING


def compute_aging_info(account: ReceivableAccount, *, as_of: date | None = None) -> dict[str, Any]:
    today = as_of or bogota_today()
    if account.balance_due <= ZERO or account.status == ReceivableAccount.STATUS_CANCELLED:
        return {"days_overdue": 0, "bucket": "paid", "bucket_label": "Pagado"}
    if not account.due_date or account.due_date >= today:
        return {"days_overdue": 0, "bucket": "current", "bucket_label": "Por vencer"}
    days = (today - account.due_date).days
    if days <= 30:
        return {"days_overdue": days, "bucket": "1_30", "bucket_label": "1–30 días"}
    if days <= 60:
        return {"days_overdue": days, "bucket": "31_60", "bucket_label": "31–60 días"}
    if days <= 90:
        return {"days_overdue": days, "bucket": "61_90", "bucket_label": "61–90 días"}
    return {"days_overdue": days, "bucket": "90_plus", "bucket_label": "+90 días"}


def recompute_account_balances(account: ReceivableAccount, *, as_of: date | None = None) -> ReceivableAccount:
    """Recalcula determinísticamente saldos, saldo a favor y estado usando Decimal."""
    debit_sum = (
        account.adjustments.filter(adjustment_type=ReceivableAdjustment.TYPE_DEBIT_NOTE).aggregate(s=Sum("amount"))["s"]
        or ZERO
    )
    credit_sum = (
        account.adjustments.filter(
            adjustment_type__in=[ReceivableAdjustment.TYPE_CREDIT_NOTE, ReceivableAdjustment.TYPE_POS_RETURN]
        ).aggregate(s=Sum("amount"))["s"]
        or ZERO
    )
    refunded_sum = account.adjustments.aggregate(s=Sum("refunded_amount"))["s"] or ZERO
    paid_sum = account.applications.filter(is_reversed=False).aggregate(s=Sum("amount"))["s"] or ZERO

    debit_total = q2(debit_sum)
    credit_total = q2(credit_sum)
    refunded_total = q2(refunded_sum)
    paid_total = q2(paid_sum)
    original_total = q2(account.original_amount)

    gross_claimable = q2(original_total + debit_total)
    net = q2(gross_claimable - credit_total - paid_total + refunded_total)
    if net > ZERO:
        balance_due = net
        credit_balance = ZERO
    else:
        balance_due = ZERO
        credit_balance = q2(abs(net))

    account.debit_adjustments_total = debit_total
    account.credit_adjustments_total = credit_total
    account.paid_total = paid_total
    account.balance_due = balance_due
    account.credit_balance = credit_balance
    account.status = compute_effective_status(account, as_of=as_of)
    account.save(
        update_fields=[
            "debit_adjustments_total",
            "credit_adjustments_total",
            "paid_total",
            "balance_due",
            "credit_balance",
            "status",
            "updated_at",
        ]
    )
    return account


def _next_receipt_number(company: Company, environment: str) -> str:
    """Genera consecutivo secuencial REC-000001 bajo bloqueo de fila Company."""
    existing = CustomerPayment.objects.filter(company=company, environment=environment).count()
    candidate_n = existing + 1
    while CustomerPayment.objects.filter(
        company=company, environment=environment, receipt_number=f"REC-{candidate_n:06d}"
    ).exists():
        candidate_n += 1
    return f"REC-{candidate_n:06d}"


def compute_idempotency_key_hash(company_id, environment: str, raw_key: str) -> str:
    """Hash SHA-256 sin truncar la clave original (elimina colisiones por prefijos largos)."""
    material = f"{company_id}|{environment}|{raw_key}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def compute_payment_fingerprint(
    *,
    account_id,
    amount: Decimal,
    payment_date: date,
    means_payment_id: int,
    reference: str,
    notes: str,
) -> str:
    canonical = json.dumps(
        {
            "account_id": str(account_id),
            "amount": f"{q2(amount):.2f}",
            "payment_date": payment_date.isoformat(),
            "means_payment_id": int(means_payment_id),
            "reference": str(reference or "").strip(),
            "notes": str(notes or "").strip(),
        },
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def compute_invoice_credit_breakdown(invoice: SalesInvoice) -> dict[str, Any]:
    """Calcula el importe exigible real de una factura usando su snapshot SalesInvoicePayment (solo lectura)."""
    invoice_total = q2(invoice.total)
    payments = list(invoice.payments.all())
    if not payments:
        if invoice.payment_terms == SalesInvoice.PAYMENT_CREDIT and invoice_total > ZERO:
            return {
                "is_credit": True,
                "original_invoice_total": invoice_total,
                "initial_cash_paid": ZERO,
                "credit_amount": invoice_total,
                "credit_due_date": invoice.credit_due_date,
                "credit_days": invoice.credit_days,
            }
        return {
            "is_credit": False,
            "original_invoice_total": invoice_total,
            "initial_cash_paid": invoice_total,
            "credit_amount": ZERO,
            "credit_due_date": None,
            "credit_days": None,
        }

    cash_total = q2(
        sum((q2(p.value_paid) for p in payments if p.payment_method_id == SalesInvoicePayment.METHOD_CASH), ZERO)
    )
    credit_rows = [p for p in payments if p.payment_method_id == SalesInvoicePayment.METHOD_CREDIT]
    credit_total = q2(sum((q2(p.value_paid) for p in credit_rows), ZERO))

    # Pago totalmente de contado (incluso si payment_terms estuviera desalineado) no genera cartera.
    remaining_after_cash = max(ZERO, q2(invoice_total - cash_total))
    if credit_rows:
        claimable = min(remaining_after_cash, credit_total) if cash_total > ZERO else min(invoice_total, credit_total)
        # Si no hay pagos en efectivo y las filas de crédito cubren el total, respetar el crédito exacto.
        if claimable <= ZERO:
            return {
                "is_credit": False,
                "original_invoice_total": invoice_total,
                "initial_cash_paid": cash_total,
                "credit_amount": ZERO,
                "credit_due_date": None,
                "credit_days": None,
            }
        first_due = next((p.due_date for p in credit_rows if p.due_date), None) or invoice.credit_due_date
        first_days = next((p.duration_days for p in credit_rows if p.duration_days is not None), None)
        return {
            "is_credit": True,
            "original_invoice_total": invoice_total,
            "initial_cash_paid": min(cash_total, invoice_total),
            "credit_amount": claimable,
            "credit_due_date": first_due,
            "credit_days": first_days if first_days is not None else invoice.credit_days,
        }

    # Si no existen filas explícitas de crédito pero la factura es a crédito y no se pagó todo de contado:
    if invoice.payment_terms == SalesInvoice.PAYMENT_CREDIT and remaining_after_cash > ZERO:
        return {
            "is_credit": True,
            "original_invoice_total": invoice_total,
            "initial_cash_paid": min(cash_total, invoice_total),
            "credit_amount": remaining_after_cash,
            "credit_due_date": invoice.credit_due_date,
            "credit_days": invoice.credit_days,
        }

    return {
        "is_credit": False,
        "original_invoice_total": invoice_total,
        "initial_cash_paid": min(cash_total, invoice_total),
        "credit_amount": ZERO,
        "credit_due_date": None,
        "credit_days": None,
    }


def record_receivable_sync_issue(
    *,
    company: Company,
    event_type: str,
    source_key: str,
    source_id: str,
    source_number: str = "",
    error: Exception | str,
    log_exception: bool = True,
) -> ReceivableSyncIssue:
    """Registra y deja recuperable cualquier fallo o dependencia pendiente de cartera."""
    err_msg = str(error)[:2000]
    if log_exception:
        logger.exception("Fallo sincronizando cartera event=%s source_key=%s: %s", event_type, source_key, err_msg)
    else:
        logger.warning("Dependencia pendiente en cartera event=%s source_key=%s: %s", event_type, source_key, err_msg)
    existing = ReceivableSyncIssue.objects.filter(source_key=source_key).first()
    if existing:
        existing.attempts += 1
        existing.error_message = err_msg
        existing.status = ReceivableSyncIssue.STATUS_PENDING
        existing.resolved_at = None
        existing.save(update_fields=["attempts", "error_message", "status", "resolved_at", "updated_at"])
        return existing
    return ReceivableSyncIssue.objects.create(
        company=company,
        environment=company.environment,
        event_type=event_type,
        source_key=source_key,
        source_id=str(source_id),
        source_number=str(source_number or "")[:60],
        error_message=err_msg,
        status=ReceivableSyncIssue.STATUS_PENDING,
        attempts=1,
    )


def resolve_receivable_sync_issue(source_key: str) -> None:
    ReceivableSyncIssue.objects.filter(
        source_key=source_key, status=ReceivableSyncIssue.STATUS_PENDING
    ).update(status=ReceivableSyncIssue.STATUS_RESOLVED, resolved_at=timezone.now(), updated_at=timezone.now())


def _apply_pending_adjustments_for_account(account: ReceivableAccount, *, actor=None) -> tuple[dict[str, Any], ...]:
    """Aplica una sola vez los ajustes pendientes en ReceivableSyncIssue que ahora tienen cuenta."""
    from apps.pos.models import PosReturn

    pending_issues = list(
        ReceivableSyncIssue.objects.filter(
            company=account.company,
            environment=account.environment,
            status=ReceivableSyncIssue.STATUS_PENDING,
            event_type__in=[
                ReceivableSyncIssue.EVENT_CREDIT_NOTE,
                ReceivableSyncIssue.EVENT_DEBIT_NOTE,
                ReceivableSyncIssue.EVENT_POS_RETURN,
            ],
        ).order_by("created_at")
    )
    if not pending_issues:
        return ()

    resolved_children: list[dict[str, Any]] = []
    for issue in pending_issues:
        source_uuid = _safe_uuid(issue.source_id)
        if not source_uuid:
            continue
        outcome: ReceivableSyncOutcome | None = None
        if issue.event_type in {ReceivableSyncIssue.EVENT_CREDIT_NOTE, ReceivableSyncIssue.EVENT_DEBIT_NOTE}:
            if not account.invoice_id:
                continue
            note = ElectronicNote.objects.filter(
                id=source_uuid,
                company=account.company,
                environment=account.environment,
                source_invoice_id=account.invoice_id,
            ).first()
            if not note:
                continue
            outcome = sync_electronic_note_to_receivable(note, actor=actor, record_pending=False)
        elif issue.event_type == ReceivableSyncIssue.EVENT_POS_RETURN:
            ret = PosReturn.objects.select_related("original_sale").filter(
                id=source_uuid,
                company=account.company,
                environment=account.environment,
            ).first()
            if not ret or not ret.original_sale_id:
                continue
            matches_invoice = bool(account.invoice_id and ret.original_sale.sales_invoice_id == account.invoice_id)
            matches_pos = bool(account.pos_sale_id and ret.original_sale_id == account.pos_sale_id)
            if not (matches_invoice or matches_pos):
                continue
            outcome = sync_pos_return_to_receivable(ret, actor=actor, record_pending=False)

        if outcome and outcome.status in {SYNC_APPLIED, SYNC_ALREADY_APPLIED, SYNC_NOT_APPLICABLE}:
            resolve_receivable_sync_issue(issue.source_key)
            resolved_children.append(
                {
                    "source_key": issue.source_key,
                    "result": outcome.status,
                    "reason": outcome.reason,
                }
            )
    return tuple(resolved_children)


def sync_receivable_for_invoice(invoice: SalesInvoice, *, actor=None) -> ReceivableSyncOutcome:
    """Crea o recupera idempotentemente la cuenta por cobrar y aplica sus ajustes pendientes.

    Retorna siempre un resultado explícito (applied, already_applied, not_applicable o pending_dependency).
    """
    if invoice.status == SalesInvoice.STATUS_REJECTED:
        return ReceivableSyncOutcome(SYNC_NOT_APPLICABLE, "La factura fue rechazada.")
    if invoice.status != SalesInvoice.STATUS_VALIDATED:
        return ReceivableSyncOutcome(SYNC_PENDING_DEPENDENCY, "La factura origen aún no está validada.")

    breakdown = compute_invoice_credit_breakdown(invoice)
    if not breakdown["is_credit"] or breakdown["credit_amount"] <= ZERO:
        return ReceivableSyncOutcome(SYNC_NOT_APPLICABLE, "La factura no es a crédito ni genera cartera.")

    idem_key = f"invoice:{invoice.id}"
    from apps.pos.models import PosSale

    linked_pos_sale = PosSale.objects.filter(sales_invoice_id=invoice.id, company_id=invoice.company_id).first()
    with transaction.atomic():
        # Bloqueo determinista de la empresa para evitar carreras en creación concurrente de la misma cuenta.
        Company.objects.select_for_update().get(pk=invoice.company_id)
        existing = ReceivableAccount.objects.select_for_update().filter(idempotency_key=idem_key).first()
        if existing:
            if linked_pos_sale and existing.pos_sale_id is None:
                existing.pos_sale_id = linked_pos_sale.id
                existing.save(update_fields=["pos_sale", "updated_at"])
            resolve_receivable_sync_issue(idem_key)
            applied_pending = _apply_pending_adjustments_for_account(existing, actor=actor)
            if applied_pending:
                existing.refresh_from_db()
            return ReceivableSyncOutcome(
                SYNC_ALREADY_APPLIED,
                "La cuenta por cobrar ya existe.",
                account=existing,
                applied_pending=applied_pending,
            )

        issue_dt = to_bogota_date(invoice.issued_at or invoice.validated_at or timezone.now())
        if breakdown["credit_due_date"]:
            due_dt = breakdown["credit_due_date"]
        else:
            days = int(breakdown["credit_days"] if breakdown["credit_days"] is not None else 30)
            due_dt = issue_dt + timedelta(days=max(days, 0))

        credit_principal = breakdown["credit_amount"]
        try:
            with transaction.atomic():
                account = ReceivableAccount.objects.create(
                    company=invoice.company,
                    environment=invoice.environment,
                    location_id=invoice.location_id,
                    customer_id=invoice.customer_id,
                    customer_name=invoice.customer_name,
                    customer_dni=invoice.customer_dni,
                    invoice=invoice,
                    pos_sale=linked_pos_sale,
                    source_number=invoice.fiscal_number or invoice.display_number,
                    currency=invoice.currency or "COP",
                    issue_date=issue_dt,
                    due_date=due_dt,
                    original_invoice_total=breakdown["original_invoice_total"],
                    initial_cash_paid=breakdown["initial_cash_paid"],
                    original_amount=credit_principal,
                    balance_due=credit_principal,
                    status=ReceivableAccount.STATUS_OVERDUE if due_dt < bogota_today() else ReceivableAccount.STATUS_PENDING,
                    idempotency_key=idem_key,
                )
        except IntegrityError:
            resolve_receivable_sync_issue(idem_key)
            existing = ReceivableAccount.objects.select_for_update().get(idempotency_key=idem_key)
            applied_pending = _apply_pending_adjustments_for_account(existing, actor=actor)
            if applied_pending:
                existing.refresh_from_db()
            return ReceivableSyncOutcome(
                SYNC_ALREADY_APPLIED,
                "La cuenta por cobrar ya fue creada concurrentemente.",
                account=existing,
                applied_pending=applied_pending,
            )

        resolve_receivable_sync_issue(idem_key)
        _audit(
            invoice.company,
            actor,
            "receivable_account_created",
            "ReceivableAccount",
            str(account.id),
            f"Cuenta por cobrar creada para factura {account.source_number}",
            {
                "invoice_id": str(invoice.id),
                "original_invoice_total": str(breakdown["original_invoice_total"]),
                "initial_cash_paid": str(breakdown["initial_cash_paid"]),
                "credit_principal": str(credit_principal),
                "due_date": due_dt.isoformat(),
            },
        )
        applied_pending = _apply_pending_adjustments_for_account(account, actor=actor)
        if applied_pending:
            account.refresh_from_db()
        return ReceivableSyncOutcome(
            SYNC_APPLIED,
            "Cuenta por cobrar creada.",
            account=account,
            applied_pending=applied_pending,
        )


def ensure_receivable_for_invoice(invoice: SalesInvoice, *, actor=None) -> ReceivableAccount | None:
    """Crea de forma idempotente la cuenta por cobrar al validar una factura a crédito o mixta."""
    return sync_receivable_for_invoice(invoice, actor=actor).account


def sync_electronic_note_to_receivable(
    note: ElectronicNote, *, actor=None, record_pending: bool = True
) -> ReceivableSyncOutcome:
    """Aplica NC o ND validada con resultado explícito y registro de dependencia pendiente."""
    if note.status == ElectronicNote.STATUS_REJECTED:
        return ReceivableSyncOutcome(SYNC_NOT_APPLICABLE, "La nota electrónica fue rechazada.")
    if note.status != ElectronicNote.STATUS_VALIDATED:
        return ReceivableSyncOutcome(SYNC_NOT_APPLICABLE, "La nota electrónica aún no está validada.")
    if not note.source_invoice_id:
        return ReceivableSyncOutcome(SYNC_NOT_APPLICABLE, "La nota electrónica no tiene factura origen.")

    source_key = f"note:{note.id}"
    adj_type = (
        ReceivableAdjustment.TYPE_CREDIT_NOTE
        if note.note_type == ElectronicNote.TYPE_CREDIT
        else ReceivableAdjustment.TYPE_DEBIT_NOTE
    )
    ev_type = (
        ReceivableSyncIssue.EVENT_CREDIT_NOTE
        if note.note_type == ElectronicNote.TYPE_CREDIT
        else ReceivableSyncIssue.EVENT_DEBIT_NOTE
    )

    with transaction.atomic():
        account = (
            ReceivableAccount.objects.select_for_update()
            .filter(invoice_id=note.source_invoice_id, company=note.company, environment=note.environment)
            .first()
        )
        if not account:
            source_invoice = SalesInvoice.objects.filter(
                id=note.source_invoice_id, company=note.company, environment=note.environment
            ).first()
            if not source_invoice:
                outcome = ReceivableSyncOutcome(
                    SYNC_PENDING_DEPENDENCY,
                    "La factura origen no existe en esta empresa y ambiente.",
                )
            elif source_invoice.status == SalesInvoice.STATUS_REJECTED:
                outcome = ReceivableSyncOutcome(
                    SYNC_NOT_APPLICABLE,
                    "La factura origen fue rechazada y no genera cartera.",
                )
            elif source_invoice.status != SalesInvoice.STATUS_VALIDATED:
                outcome = ReceivableSyncOutcome(
                    SYNC_PENDING_DEPENDENCY,
                    "La factura origen aún no está validada.",
                )
            else:
                breakdown = compute_invoice_credit_breakdown(source_invoice)
                if not breakdown["is_credit"] or breakdown["credit_amount"] <= ZERO:
                    outcome = ReceivableSyncOutcome(
                        SYNC_NOT_APPLICABLE,
                        "La factura origen es de contado y no genera cartera.",
                    )
                else:
                    outcome = ReceivableSyncOutcome(
                        SYNC_PENDING_DEPENDENCY,
                        "La cuenta por cobrar de la factura origen aún no existe.",
                    )
        else:
            from apps.pos.models import PosReturn

            linked_pos_return = PosReturn.objects.filter(
                electronic_note_id=note.id, company=note.company, environment=note.environment
            ).first()
            linked_refunded = q2(linked_pos_return.refunded_total or ZERO) if linked_pos_return else ZERO

            existing = ReceivableAdjustment.objects.filter(source_key=source_key).first()
            if existing:
                if linked_refunded > ZERO and existing.refunded_amount != linked_refunded:
                    existing.refunded_amount = linked_refunded
                    existing.save(update_fields=["refunded_amount"])
                    recompute_account_balances(account)
                resolve_receivable_sync_issue(source_key)
                outcome = ReceivableSyncOutcome(
                    SYNC_ALREADY_APPLIED,
                    "La nota ya fue aplicada anteriormente.",
                    account=account,
                    adjustment=existing,
                )
            else:
                eff_date = to_bogota_date(note.validated_at or timezone.now())
                amount = q2(note.total)
                try:
                    with transaction.atomic():
                        adj = ReceivableAdjustment.objects.create(
                            account=account,
                            adjustment_type=adj_type,
                            source_key=source_key,
                            source_number=note.fiscal_number or note.display_number,
                            amount=amount,
                            refunded_amount=linked_refunded,
                            effective_date=eff_date,
                            description=(note.correction_name or note.notes or adj_type)[:255],
                        )
                except IntegrityError:
                    existing = ReceivableAdjustment.objects.get(source_key=source_key)
                    resolve_receivable_sync_issue(source_key)
                    outcome = ReceivableSyncOutcome(
                        SYNC_ALREADY_APPLIED,
                        "La nota ya fue aplicada concurrentemente.",
                        account=account,
                        adjustment=existing,
                    )
                else:
                    recompute_account_balances(account)
                    resolve_receivable_sync_issue(source_key)
                    _audit(
                        account.company,
                        actor,
                        f"receivable_{adj_type}_applied",
                        "ReceivableAdjustment",
                        str(adj.id),
                        f"{adj.get_adjustment_type_display()} {adj.source_number} aplicada a {account.source_number}",
                        {
                            "account_id": str(account.id),
                            "amount": str(amount),
                            "balance_due": str(account.balance_due),
                            "credit_balance": str(account.credit_balance),
                        },
                    )
                    outcome = ReceivableSyncOutcome(
                        SYNC_APPLIED,
                        "Nota aplicada a cartera.",
                        account=account,
                        adjustment=adj,
                    )

    if outcome.status == SYNC_PENDING_DEPENDENCY and record_pending:
        record_receivable_sync_issue(
            company=note.company,
            event_type=ev_type,
            source_key=source_key,
            source_id=str(note.id),
            source_number=note.fiscal_number or note.display_number,
            error=outcome.reason,
            log_exception=False,
        )
    elif outcome.status == SYNC_NOT_APPLICABLE:
        resolve_receivable_sync_issue(source_key)

    return outcome


def apply_electronic_note_to_receivable(note: ElectronicNote, *, actor=None) -> ReceivableAdjustment | None:
    """Aplica NC o ND validada sobre la cuenta por cobrar de la factura origen sin duplicar."""
    return sync_electronic_note_to_receivable(note, actor=actor, record_pending=True).adjustment


def sync_pos_return_to_receivable(
    pos_return, *, actor=None, record_pending: bool = True
) -> ReceivableSyncOutcome:
    """Aplica devolución POS validada con resultado explícito y registro de dependencia pendiente."""
    from apps.pos.models import PosSale

    source_key = f"pos_return:{pos_return.id}"
    if pos_return.fiscal_status != PosSale.FISCAL_ACCEPTED:
        outcome = ReceivableSyncOutcome(
            SYNC_NOT_APPLICABLE,
            "La devolución POS aún no tiene aceptación fiscal.",
        )
        if outcome.status == SYNC_NOT_APPLICABLE:
            resolve_receivable_sync_issue(source_key)
        return outcome
    # Evitar doble contabilización: si está ligada a ElectronicNote ya fue aplicada por apply_electronic_note_to_receivable.
    if pos_return.electronic_note_id:
        resolve_receivable_sync_issue(source_key)
        return ReceivableSyncOutcome(
            SYNC_NOT_APPLICABLE,
            "La devolución POS está asociada a una nota electrónica.",
        )
    if not pos_return.original_sale_id:
        resolve_receivable_sync_issue(source_key)
        return ReceivableSyncOutcome(
            SYNC_NOT_APPLICABLE,
            "La devolución POS no tiene venta origen asociada.",
        )

    with transaction.atomic():
        orig_sale = PosSale.objects.filter(
            id=pos_return.original_sale_id,
            company=pos_return.company,
            environment=pos_return.environment,
        ).first()
        if not orig_sale:
            outcome = ReceivableSyncOutcome(
                SYNC_PENDING_DEPENDENCY,
                "La venta POS origen no existe en esta empresa y ambiente.",
            )
        else:
            account = None
            if orig_sale.sales_invoice_id:
                account = (
                    ReceivableAccount.objects.select_for_update()
                    .filter(
                        invoice_id=orig_sale.sales_invoice_id,
                        company=pos_return.company,
                        environment=pos_return.environment,
                    )
                    .first()
                )
            if not account:
                account = (
                    ReceivableAccount.objects.select_for_update()
                    .filter(
                        pos_sale_id=orig_sale.id,
                        company=pos_return.company,
                        environment=pos_return.environment,
                    )
                    .first()
                )

            if not account:
                if orig_sale.sales_invoice_id:
                    source_invoice = SalesInvoice.objects.filter(
                        id=orig_sale.sales_invoice_id,
                        company=pos_return.company,
                        environment=pos_return.environment,
                    ).first()
                    if not source_invoice:
                        outcome = ReceivableSyncOutcome(
                            SYNC_PENDING_DEPENDENCY,
                            "La factura origen de la venta POS no existe en esta empresa y ambiente.",
                        )
                    elif source_invoice.status == SalesInvoice.STATUS_REJECTED:
                        outcome = ReceivableSyncOutcome(
                            SYNC_NOT_APPLICABLE,
                            "La factura origen de la venta POS fue rechazada.",
                        )
                    elif source_invoice.status != SalesInvoice.STATUS_VALIDATED:
                        outcome = ReceivableSyncOutcome(
                            SYNC_PENDING_DEPENDENCY,
                            "La factura origen de la venta POS aún no está validada.",
                        )
                    else:
                        breakdown = compute_invoice_credit_breakdown(source_invoice)
                        if not breakdown["is_credit"] or breakdown["credit_amount"] <= ZERO:
                            outcome = ReceivableSyncOutcome(
                                SYNC_NOT_APPLICABLE,
                                "La factura origen de la venta POS es de contado y no genera cartera.",
                            )
                        else:
                            outcome = ReceivableSyncOutcome(
                                SYNC_PENDING_DEPENDENCY,
                                "La cuenta por cobrar de la factura origen aún no existe.",
                            )
                else:
                    outcome = ReceivableSyncOutcome(
                        SYNC_NOT_APPLICABLE,
                        "La venta POS origen no tiene factura a crédito ni cuenta por cobrar.",
                    )
            else:
                existing = ReceivableAdjustment.objects.filter(source_key=source_key).first()
                if existing:
                    resolve_receivable_sync_issue(source_key)
                    outcome = ReceivableSyncOutcome(
                        SYNC_ALREADY_APPLIED,
                        "La devolución POS ya fue aplicada anteriormente.",
                        account=account,
                        adjustment=existing,
                    )
                else:
                    eff_date = to_bogota_date(pos_return.fiscal_validated_at or timezone.now())
                    amount = q2(pos_return.total)
                    refunded_amt = q2(pos_return.refunded_total or ZERO)
                    try:
                        with transaction.atomic():
                            adj = ReceivableAdjustment.objects.create(
                                account=account,
                                adjustment_type=ReceivableAdjustment.TYPE_POS_RETURN,
                                source_key=source_key,
                                source_number=pos_return.fiscal_number or pos_return.return_number,
                                amount=amount,
                                refunded_amount=refunded_amt,
                                effective_date=eff_date,
                                description=(pos_return.reason_label or "Devolución POS")[:255],
                            )
                    except IntegrityError:
                        existing = ReceivableAdjustment.objects.get(source_key=source_key)
                        resolve_receivable_sync_issue(source_key)
                        outcome = ReceivableSyncOutcome(
                            SYNC_ALREADY_APPLIED,
                            "La devolución POS ya fue aplicada concurrentemente.",
                            account=account,
                            adjustment=existing,
                        )
                    else:
                        recompute_account_balances(account)
                        resolve_receivable_sync_issue(source_key)
                        _audit(
                            account.company,
                            actor,
                            "receivable_pos_return_applied",
                            "ReceivableAdjustment",
                            str(adj.id),
                            f"Devolución POS {adj.source_number} aplicada a {account.source_number}",
                            {
                                "account_id": str(account.id),
                                "amount": str(amount),
                                "balance_due": str(account.balance_due),
                                "credit_balance": str(account.credit_balance),
                            },
                        )
                        outcome = ReceivableSyncOutcome(
                            SYNC_APPLIED,
                            "Devolución POS aplicada a cartera.",
                            account=account,
                            adjustment=adj,
                        )

    if outcome.status == SYNC_PENDING_DEPENDENCY and record_pending:
        record_receivable_sync_issue(
            company=pos_return.company,
            event_type=ReceivableSyncIssue.EVENT_POS_RETURN,
            source_key=source_key,
            source_id=str(pos_return.id),
            source_number=pos_return.fiscal_number or pos_return.return_number,
            error=outcome.reason,
            log_exception=False,
        )
    elif outcome.status == SYNC_NOT_APPLICABLE:
        resolve_receivable_sync_issue(source_key)

    return outcome


def apply_pos_return_to_receivable(pos_return, *, actor=None) -> ReceivableAdjustment | None:
    """Aplica devolución POS validada sobre la cuenta por cobrar (omite si ya tiene ElectronicNote)."""
    return sync_pos_return_to_receivable(pos_return, actor=actor, record_pending=True).adjustment


def register_payment(
    *,
    company: Company,
    account_id,
    amount_raw: Any,
    payment_date_raw: Any,
    means_payment_id: Any,
    reference: str = "",
    notes: str = "",
    idempotency_key: str | None = None,
    collection_shift_id=None,
    actor=None,
) -> tuple[CustomerPayment, ReceivableAccount, bool]:
    """Registra abono/pago con bloqueo concurrente, validación estricta Decimal e idempotencia.

    Retorna `(payment, updated_account, created)`.
    """
    amount = q2(amount_raw)
    if amount <= ZERO:
        raise ReceivableError("El valor del abono debe ser mayor a $ 0.", code="invalid_amount", status_code=400)

    if isinstance(payment_date_raw, date):
        pay_date = payment_date_raw
    else:
        try:
            pay_date = date.fromisoformat(str(payment_date_raw or bogota_today().isoformat())[:10])
        except ValueError as exc:
            raise ReceivableError("La fecha de pago no es válida.", code="invalid_date", status_code=400) from exc

    try:
        mp_id = int(means_payment_id or 10)
    except (TypeError, ValueError) as exc:
        raise ReceivableError("Selecciona un medio de pago válido.", code="invalid_payment_mean", status_code=400) from exc

    mp_name = resolve_payment_mean_name(mp_id)
    if not mp_name or mp_name.isdigit():
        raise ReceivableError("Selecciona un medio de pago válido del catálogo.", code="invalid_payment_mean", status_code=400)

    clean_ref = str(reference or "").strip()[:120]
    clean_notes = str(notes or "").strip()
    raw_idem = str(idempotency_key or "").strip()
    if not raw_idem:
        raise ReceivableError(
            "Se requiere una clave de idempotencia para registrar el pago.",
            code="idempotency_key_required",
            status_code=400,
        )
    hashed_idem = compute_idempotency_key_hash(company.id, company.environment, raw_idem)
    fingerprint = compute_payment_fingerprint(
        account_id=account_id,
        amount=amount,
        payment_date=pay_date,
        means_payment_id=mp_id,
        reference=clean_ref,
        notes=clean_notes,
    )

    with transaction.atomic():
        # Bloqueo determinista de la empresa para serializar numeración de recibo y evitar carreras concurrentes.
        Company.objects.select_for_update().get(pk=company.id)

        if hashed_idem:
            existing_pay = CustomerPayment.objects.select_for_update().filter(idempotency_key=hashed_idem).first()
            if existing_pay:
                app = existing_pay.applications.select_related("account").first()
                acc = app.account if app else ReceivableAccount.objects.filter(id=account_id, company=company).first()
                stored_fp = existing_pay.request_fingerprint or compute_payment_fingerprint(
                    account_id=acc.id if acc else "",
                    amount=existing_pay.amount,
                    payment_date=existing_pay.payment_date,
                    means_payment_id=existing_pay.means_payment_id,
                    reference=existing_pay.reference,
                    notes=existing_pay.notes,
                )
                if stored_fp != fingerprint:
                    raise ReceivableError(
                        "La clave de idempotencia ya fue utilizada con datos diferentes (cuenta, monto, medio, fecha, referencia u observación).",
                        code="idempotency_conflict",
                        status_code=409,
                    )
                return existing_pay, acc, False

        account = (
            ReceivableAccount.objects.select_for_update()
            .filter(id=account_id, company=company, environment=company.environment)
            .first()
        )
        if not account:
            raise ReceivableError("Cuenta por cobrar no encontrada en esta empresa y ambiente.", code="account_not_found", status_code=404)

        recompute_account_balances(account)
        if account.balance_due <= ZERO:
            raise ReceivableError(
                "Esta factura ya está completamente pagada; no admite nuevos abonos.",
                code="account_already_paid",
                status_code=409,
            )
        if amount > account.balance_due:
            raise ReceivableError(
                f"El abono ($ {amount:,.2f}) supera el saldo pendiente ($ {account.balance_due:,.2f}). "
                "No se permiten sobrepagos no autorizados.",
                code="overpayment_not_allowed",
                status_code=400,
            )

        collection_shift = None
        cash_movement = None
        if collection_shift_id and mp_id == 10:
            from apps.pos.models import PosCashMovement, PosShift

            shift_uuid = _safe_uuid(collection_shift_id)
            if not shift_uuid:
                raise ReceivableError("El turno de caja seleccionado no es válido.", code="invalid_shift", status_code=400)
            collection_shift = (
                PosShift.objects.select_for_update()
                .filter(id=shift_uuid, company=company, environment=company.environment)
                .first()
            )
            if not collection_shift:
                raise ReceivableError("Turno de caja no encontrado en esta empresa y ambiente.", code="shift_not_found", status_code=404)
            if collection_shift.status != PosShift.STATUS_OPEN:
                raise ReceivableError(
                    "El turno seleccionado está cerrado. Abre un turno vigente para ingresar efectivo a caja.",
                    code="shift_closed",
                    status_code=409,
                )

        receipt_number = _next_receipt_number(company, company.environment)
        if collection_shift is not None:
            from apps.pos.models import PosCashMovement

            cash_movement = PosCashMovement.objects.create(
                company=company,
                shift=collection_shift,
                movement_type=PosCashMovement.TYPE_CASH_IN,
                amount=amount,
                reason=f"Abono cartera {receipt_number} · {account.source_number}"[:255],
                reference=clean_ref or receipt_number,
                created_by=actor,
            )
            collection_shift.expected_cash_amount = q2(collection_shift.expected_cash_amount + amount)
            collection_shift.save(update_fields=["expected_cash_amount"])

        payment = CustomerPayment.objects.create(
            company=company,
            environment=company.environment,
            receipt_number=receipt_number,
            customer_id=account.customer_id,
            customer_name=account.customer_name,
            customer_dni=account.customer_dni,
            payment_date=pay_date,
            amount=amount,
            means_payment_id=mp_id,
            means_payment_name=mp_name,
            reference=clean_ref,
            notes=clean_notes,
            status=CustomerPayment.STATUS_ACTIVE,
            collection_shift=collection_shift,
            cash_movement=cash_movement,
            idempotency_key=hashed_idem,
            request_fingerprint=fingerprint,
            created_by=actor,
        )
        PaymentApplication.objects.create(account=account, payment=payment, amount=amount)
        recompute_account_balances(account)

        _audit(
            company,
            actor,
            "receivable_payment_registered",
            "CustomerPayment",
            str(payment.id),
            f"Abono {receipt_number} registrado por {amount} en {account.source_number}",
            {
                "account_id": str(account.id),
                "invoice_number": account.source_number,
                "amount": str(amount),
                "means_payment_name": mp_name,
                "collection_shift_id": str(collection_shift.id) if collection_shift else None,
                "sale_shift_id": str(account.pos_sale.shift_id) if account.pos_sale_id and account.pos_sale else None,
                "balance_due_after": str(account.balance_due),
                "status_after": account.status,
            },
        )
        return payment, account, True


def reverse_payment(
    *,
    company: Company,
    payment_id,
    reason: str,
    reversal_shift_id=None,
    actor=None,
) -> tuple[CustomerPayment, ReceivableAccount, ReceivableReversal]:
    """Reversa un pago conservando su historial y restaurando el saldo de forma atómica."""
    clean_reason = str(reason or "").strip()
    if len(clean_reason) < 4:
        raise ReceivableError("Indica el motivo del reverso (mínimo 4 caracteres).", code="reason_required", status_code=400)

    with transaction.atomic():
        payment = (
            CustomerPayment.objects.select_for_update()
            .filter(id=payment_id, company=company, environment=company.environment)
            .first()
        )
        if not payment:
            raise ReceivableError("Pago no encontrado en esta empresa y ambiente.", code="payment_not_found", status_code=404)
        if payment.status == CustomerPayment.STATUS_REVERSED:
            raise ReceivableError("Este pago ya fue reversado anteriormente.", code="already_reversed", status_code=409)

        app = PaymentApplication.objects.select_for_update().select_related("account").filter(payment=payment).first()
        if not app:
            raise ReceivableError("El pago no tiene aplicación de cartera asociada.", code="application_not_found", status_code=409)

        account = ReceivableAccount.objects.select_for_update().get(pk=app.account_id)
        now = timezone.now()

        historical_shift_closed = False
        reversal_cash_shift_id = None
        if payment.collection_shift_id and payment.means_payment_id == 10:
            from apps.pos.models import PosCashMovement, PosShift

            orig_shift = PosShift.objects.select_for_update().get(pk=payment.collection_shift_id)
            target_shift = None
            if orig_shift.status == PosShift.STATUS_OPEN:
                target_shift = orig_shift
            else:
                historical_shift_closed = True
                if reversal_shift_id:
                    rev_uuid = _safe_uuid(reversal_shift_id)
                    if not rev_uuid:
                        raise ReceivableError("El turno de caja para el reverso no es válido.", code="invalid_shift", status_code=400)
                    target_shift = (
                        PosShift.objects.select_for_update()
                        .filter(id=rev_uuid, company=company, environment=company.environment, status=PosShift.STATUS_OPEN)
                        .first()
                    )
                    if not target_shift:
                        raise ReceivableError(
                            "El turno seleccionado para registrar la salida de efectivo no está abierto.",
                            code="shift_closed",
                            status_code=409,
                        )
            if target_shift is not None:
                if target_shift.expected_cash_amount < payment.amount:
                    raise ReceivableError(
                        f"Efectivo insuficiente en el turno actual (disponible: $ {target_shift.expected_cash_amount:,.2f}).",
                        code="insufficient_cash",
                        status_code=409,
                    )
                PosCashMovement.objects.create(
                    company=company,
                    shift=target_shift,
                    movement_type=PosCashMovement.TYPE_CASH_OUT,
                    amount=payment.amount,
                    reason=f"Reverso abono cartera {payment.receipt_number}: {clean_reason}"[:255],
                    reference=payment.receipt_number,
                    created_by=actor,
                )
                target_shift.expected_cash_amount = q2(target_shift.expected_cash_amount - payment.amount)
                target_shift.save(update_fields=["expected_cash_amount"])
                reversal_cash_shift_id = str(target_shift.id)

        app.is_reversed = True
        app.reversed_at = now
        app.save(update_fields=["is_reversed", "reversed_at"])

        payment.status = CustomerPayment.STATUS_REVERSED
        payment.reversed_at = now
        payment.reversed_by = actor
        payment.reversal_reason = clean_reason
        payment.save(update_fields=["status", "reversed_at", "reversed_by", "reversal_reason", "updated_at"])

        rev = ReceivableReversal.objects.create(
            company=company,
            environment=company.environment,
            payment=payment,
            account=account,
            reversed_amount=payment.amount,
            reason=clean_reason,
            created_by=actor,
        )
        recompute_account_balances(account)

        _audit(
            company,
            actor,
            "receivable_payment_reversed",
            "CustomerPayment",
            str(payment.id),
            f"Pago {payment.receipt_number} reversado en {account.source_number}",
            {
                "account_id": str(account.id),
                "reversal_id": str(rev.id),
                "reversed_amount": str(payment.amount),
                "reason": clean_reason,
                "collection_shift_id": str(payment.collection_shift_id) if payment.collection_shift_id else None,
                "reversal_cash_shift_id": reversal_cash_shift_id,
                "historical_shift_closed": historical_shift_closed,
                "balance_due_after": str(account.balance_due),
                "status_after": account.status,
            },
        )
        return payment, account, rev


def sync_account_statuses_for_company(company: Company) -> None:
    """Actualiza estado vencido dinámicamente de forma segura bajo transacción."""
    today = bogota_today()
    with transaction.atomic():
        overdue_ids = list(
            ReceivableAccount.objects.select_for_update()
            .filter(
                company=company,
                environment=company.environment,
                balance_due__gt=ZERO,
                due_date__lt=today,
            )
            .exclude(
                status__in=[
                    ReceivableAccount.STATUS_OVERDUE,
                    ReceivableAccount.STATUS_CANCELLED,
                    ReceivableAccount.STATUS_PAID,
                ]
            )
            .values_list("id", flat=True)
        )
        if overdue_ids:
            ReceivableAccount.objects.filter(id__in=overdue_ids, balance_due__gt=ZERO).update(
                status=ReceivableAccount.STATUS_OVERDUE, updated_at=timezone.now()
            )


def retry_pending_sync_issues(*, company: Company | None = None, environment: str = "sandbox", actor=None) -> dict[str, Any]:
    """Reintenta de forma idempotente los fallos pendientes respetando dependencias y orden de eventos."""
    from apps.pos.models import PosReturn

    priority = {
        ReceivableSyncIssue.EVENT_INVOICE_CREATED: 0,
        ReceivableSyncIssue.EVENT_CREDIT_NOTE: 1,
        ReceivableSyncIssue.EVENT_DEBIT_NOTE: 1,
        ReceivableSyncIssue.EVENT_POS_RETURN: 2,
    }

    qs = ReceivableSyncIssue.objects.filter(status=ReceivableSyncIssue.STATUS_PENDING, environment=environment)
    if company is not None:
        qs = qs.filter(company=company)
    ordered_ids = [
        row.id
        for row in sorted(
            qs.only("id", "event_type", "created_at"),
            key=lambda r: (priority.get(r.event_type, 9), r.created_at),
        )
    ]

    counts = {
        SYNC_APPLIED: 0,
        SYNC_ALREADY_APPLIED: 0,
        SYNC_NOT_APPLICABLE: 0,
        SYNC_PENDING_DEPENDENCY: 0,
    }
    resolved = 0
    failed = 0
    details: list[dict[str, Any]] = []

    def _record_outcome(source_key: str, status_val: str, reason: str) -> None:
        nonlocal resolved
        if status_val in counts:
            counts[status_val] += 1
        if status_val in {SYNC_APPLIED, SYNC_ALREADY_APPLIED, SYNC_NOT_APPLICABLE}:
            resolved += 1
        details.append({"source_key": source_key, "result": status_val, "reason": reason})

    for issue_id in ordered_ids:
        issue = (
            ReceivableSyncIssue.objects.select_related("company")
            .filter(id=issue_id, status=ReceivableSyncIssue.STATUS_PENDING)
            .first()
        )
        if not issue:
            continue
        try:
            source_uuid = _safe_uuid(issue.source_id)
            if not source_uuid:
                reason = "El identificador del documento origen no es válido."
                record_receivable_sync_issue(
                    company=issue.company,
                    event_type=issue.event_type,
                    source_key=issue.source_key,
                    source_id=issue.source_id,
                    source_number=issue.source_number,
                    error=reason,
                    log_exception=False,
                )
                _record_outcome(issue.source_key, SYNC_PENDING_DEPENDENCY, reason)
                continue

            outcome: ReceivableSyncOutcome | None = None
            if issue.event_type == ReceivableSyncIssue.EVENT_INVOICE_CREATED:
                inv = SalesInvoice.objects.filter(
                    id=source_uuid, company=issue.company, environment=issue.environment
                ).first()
                if not inv:
                    outcome = ReceivableSyncOutcome(
                        SYNC_PENDING_DEPENDENCY,
                        "La factura origen no existe en esta empresa y ambiente.",
                    )
                else:
                    outcome = sync_receivable_for_invoice(inv, actor=actor)
            elif issue.event_type in {ReceivableSyncIssue.EVENT_CREDIT_NOTE, ReceivableSyncIssue.EVENT_DEBIT_NOTE}:
                note = ElectronicNote.objects.filter(
                    id=source_uuid, company=issue.company, environment=issue.environment
                ).first()
                if not note:
                    outcome = ReceivableSyncOutcome(
                        SYNC_PENDING_DEPENDENCY,
                        "La nota electrónica origen no existe en esta empresa y ambiente.",
                    )
                else:
                    outcome = sync_electronic_note_to_receivable(note, actor=actor, record_pending=False)
            elif issue.event_type == ReceivableSyncIssue.EVENT_POS_RETURN:
                ret = PosReturn.objects.filter(
                    id=source_uuid, company=issue.company, environment=issue.environment
                ).first()
                if not ret:
                    outcome = ReceivableSyncOutcome(
                        SYNC_PENDING_DEPENDENCY,
                        "La devolución POS origen no existe en esta empresa y ambiente.",
                    )
                else:
                    outcome = sync_pos_return_to_receivable(ret, actor=actor, record_pending=False)
            else:
                outcome = ReceivableSyncOutcome(
                    SYNC_PENDING_DEPENDENCY,
                    f"Tipo de evento de sincronización no reconocido: {issue.event_type}.",
                )

            if outcome.status == SYNC_PENDING_DEPENDENCY:
                record_receivable_sync_issue(
                    company=issue.company,
                    event_type=issue.event_type,
                    source_key=issue.source_key,
                    source_id=issue.source_id,
                    source_number=issue.source_number,
                    error=outcome.reason,
                    log_exception=False,
                )
            else:
                resolve_receivable_sync_issue(issue.source_key)

            _record_outcome(issue.source_key, outcome.status, outcome.reason)
            for child in outcome.applied_pending:
                _record_outcome(child["source_key"], child["result"], child["reason"])
        except Exception as exc:
            record_receivable_sync_issue(
                company=issue.company,
                event_type=issue.event_type,
                source_key=issue.source_key,
                source_id=issue.source_id,
                source_number=issue.source_number,
                error=exc,
            )
            failed += 1
            details.append({"source_key": issue.source_key, "result": "failed", "error": str(exc)[:200]})

    return {
        "resolved": resolved,
        "applied": counts[SYNC_APPLIED],
        "already_applied": counts[SYNC_ALREADY_APPLIED],
        "not_applicable": counts[SYNC_NOT_APPLICABLE],
        "pending_dependency": counts[SYNC_PENDING_DEPENDENCY],
        "failed": failed,
        "details": details,
    }


def reconcile_historical_credit_invoices(
    *, company: Company | None = None, environment: str | None = None, actor=None
) -> dict[str, Any]:
    """Concilia de forma automática, segura e idempotente facturas históricas validadas a crédito.

    No inventa abonos ni altera documentos fiscales (SalesInvoicePayment, XML, CUFE, inventario o cupos).
    """
    from apps.pos.models import PosReturn

    invoices = SalesInvoice.objects.filter(status=SalesInvoice.STATUS_VALIDATED).prefetch_related("payments")
    if company is not None:
        invoices = invoices.filter(company=company)
    if environment:
        invoices = invoices.filter(environment=environment)
    invoices = invoices.order_by("issued_at", "created_at")

    stats = {
        "created": 0,
        "already_existed": 0,
        "not_credit": 0,
        "notes_applied": 0,
        "pos_returns_applied": 0,
    }
    for inv in invoices:
        outcome = sync_receivable_for_invoice(inv, actor=actor)
        if outcome.status == SYNC_APPLIED:
            stats["created"] += 1
        elif outcome.status == SYNC_ALREADY_APPLIED:
            stats["already_existed"] += 1
        else:
            stats["not_credit"] += 1
            continue

        if outcome.account:
            for note in ElectronicNote.objects.filter(
                company=inv.company,
                environment=inv.environment,
                source_invoice=inv,
                status=ElectronicNote.STATUS_VALIDATED,
            ):
                note_out = sync_electronic_note_to_receivable(note, actor=actor, record_pending=False)
                if note_out.status == SYNC_APPLIED:
                    stats["notes_applied"] += 1
            for ret in PosReturn.objects.filter(
                company=inv.company,
                environment=inv.environment,
                original_sale__sales_invoice=inv,
                electronic_note__isnull=True,
                fiscal_status="accepted",
            ):
                ret_out = sync_pos_return_to_receivable(ret, actor=actor, record_pending=False)
                if ret_out.status == SYNC_APPLIED:
                    stats["pos_returns_applied"] += 1

    return stats
