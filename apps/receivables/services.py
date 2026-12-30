from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.companies.models import Company
from apps.dian.payment_means import DIAN_PAYMENT_MEANS_NAMES, PRIORITY_PAYMENT_MEANS, resolve_payment_mean_name
from apps.invoicing.models import ElectronicNote, SalesInvoice
from apps.receivables.models import (
    CustomerPayment,
    PaymentApplication,
    ReceivableAccount,
    ReceivableAdjustment,
    ReceivableReversal,
)

Q2 = Decimal("0.01")
ZERO = Decimal("0.00")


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
    today = as_of or timezone.localdate()
    if account.balance_due <= ZERO:
        return ReceivableAccount.STATUS_PAID
    if account.due_date and account.due_date < today:
        return ReceivableAccount.STATUS_OVERDUE
    if account.paid_total > ZERO or account.credit_adjustments_total > ZERO:
        return ReceivableAccount.STATUS_PARTIAL
    return ReceivableAccount.STATUS_PENDING


def compute_aging_info(account: ReceivableAccount, *, as_of: date | None = None) -> dict[str, Any]:
    today = as_of or timezone.localdate()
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
    paid_sum = account.applications.filter(is_reversed=False).aggregate(s=Sum("amount"))["s"] or ZERO

    debit_total = q2(debit_sum)
    credit_total = q2(credit_sum)
    paid_total = q2(paid_sum)
    original_total = q2(account.original_amount)

    gross_claimable = q2(original_total + debit_total)
    net = q2(gross_claimable - credit_total - paid_total)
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


def ensure_receivable_for_invoice(invoice: SalesInvoice, *, actor=None) -> ReceivableAccount | None:
    """Crea de forma idempotente la cuenta por cobrar al validar una factura a crédito."""
    if invoice.status != SalesInvoice.STATUS_VALIDATED:
        return None
    if invoice.payment_terms != SalesInvoice.PAYMENT_CREDIT:
        return None

    idem_key = f"invoice:{invoice.id}"
    with transaction.atomic():
        existing = ReceivableAccount.objects.select_for_update().filter(idempotency_key=idem_key).first()
        if existing:
            return existing

        issue_dt = (invoice.issued_at or invoice.validated_at or timezone.now()).date()
        if invoice.credit_due_date:
            due_dt = invoice.credit_due_date
        else:
            days = int(invoice.credit_days or 30)
            due_dt = issue_dt + timedelta(days=max(days, 0))

        total = q2(invoice.total)
        try:
            account = ReceivableAccount.objects.create(
                company=invoice.company,
                environment=invoice.environment,
                location_id=invoice.location_id,
                customer_id=invoice.customer_id,
                customer_name=invoice.customer_name,
                customer_dni=invoice.customer_dni,
                invoice=invoice,
                source_number=invoice.fiscal_number or invoice.display_number,
                currency=invoice.currency or "COP",
                issue_date=issue_dt,
                due_date=due_dt,
                original_amount=total,
                balance_due=total,
                status=ReceivableAccount.STATUS_OVERDUE if due_dt < timezone.localdate() else ReceivableAccount.STATUS_PENDING,
                idempotency_key=idem_key,
            )
        except IntegrityError:
            return ReceivableAccount.objects.get(idempotency_key=idem_key)

        _audit(
            invoice.company,
            actor,
            "receivable_account_created",
            "ReceivableAccount",
            str(account.id),
            f"Cuenta por cobrar creada para factura {account.source_number}",
            {"invoice_id": str(invoice.id), "amount": str(total), "due_date": due_dt.isoformat()},
        )
        return account


def apply_electronic_note_to_receivable(note: ElectronicNote, *, actor=None) -> ReceivableAdjustment | None:
    """Aplica NC o ND validada sobre la cuenta por cobrar de la factura origen sin duplicar."""
    if note.status != ElectronicNote.STATUS_VALIDATED or not note.source_invoice_id:
        return None
    source_key = f"note:{note.id}"
    adj_type = (
        ReceivableAdjustment.TYPE_CREDIT_NOTE
        if note.note_type == ElectronicNote.TYPE_CREDIT
        else ReceivableAdjustment.TYPE_DEBIT_NOTE
    )
    with transaction.atomic():
        account = ReceivableAccount.objects.select_for_update().filter(invoice_id=note.source_invoice_id).first()
        if not account:
            return None
        existing = ReceivableAdjustment.objects.filter(source_key=source_key).first()
        if existing:
            return existing
        eff_date = (note.validated_at or timezone.now()).date()
        amount = q2(note.total)
        adj = ReceivableAdjustment.objects.create(
            account=account,
            adjustment_type=adj_type,
            source_key=source_key,
            source_number=note.fiscal_number or note.display_number,
            amount=amount,
            effective_date=eff_date,
            description=(note.correction_name or note.notes or adj_type)[:255],
        )
        recompute_account_balances(account)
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
        return adj


def apply_pos_return_to_receivable(pos_return, *, actor=None) -> ReceivableAdjustment | None:
    """Aplica devolución POS validada sobre la cuenta por cobrar (omite si ya tiene ElectronicNote)."""
    from apps.pos.models import PosSale

    if pos_return.fiscal_status != PosSale.FISCAL_ACCEPTED:
        return None
    # Evitar doble contabilización: si está ligada a ElectronicNote ya fue aplicada por apply_electronic_note_to_receivable.
    if pos_return.electronic_note_id:
        return None

    orig_sale = pos_return.original_sale
    if not orig_sale:
        return None
    source_key = f"pos_return:{pos_return.id}"
    with transaction.atomic():
        account = None
        if orig_sale.sales_invoice_id:
            account = ReceivableAccount.objects.select_for_update().filter(invoice_id=orig_sale.sales_invoice_id).first()
        if not account:
            account = ReceivableAccount.objects.select_for_update().filter(pos_sale_id=orig_sale.id).first()
        if not account:
            return None
        existing = ReceivableAdjustment.objects.filter(source_key=source_key).first()
        if existing:
            return existing
        eff_date = (pos_return.fiscal_validated_at or timezone.now()).date()
        amount = q2(pos_return.total)
        adj = ReceivableAdjustment.objects.create(
            account=account,
            adjustment_type=ReceivableAdjustment.TYPE_POS_RETURN,
            source_key=source_key,
            source_number=pos_return.fiscal_number or pos_return.return_number,
            amount=amount,
            effective_date=eff_date,
            description=(pos_return.reason_label or "Devolución POS")[:255],
        )
        recompute_account_balances(account)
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
        return adj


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
            pay_date = date.fromisoformat(str(payment_date_raw or timezone.localdate().isoformat())[:10])
        except ValueError as exc:
            raise ReceivableError("La fecha de pago no es válida.", code="invalid_date", status_code=400) from exc

    try:
        mp_id = int(means_payment_id or 10)
    except (TypeError, ValueError) as exc:
        raise ReceivableError("Selecciona un medio de pago válido.", code="invalid_payment_mean", status_code=400) from exc

    mp_name = resolve_payment_mean_name(mp_id)
    if not mp_name or mp_name.isdigit():
        raise ReceivableError("Selecciona un medio de pago válido del catálogo.", code="invalid_payment_mean", status_code=400)

    clean_idem = str(idempotency_key or "").strip()[:120] or None
    scoped_idem = f"{company.id}:{company.environment}:{clean_idem}"[:120] if clean_idem else None

    with transaction.atomic():
        # Bloqueo determinista de la empresa para serializar numeración de recibo y evitar carreras concurrentes.
        Company.objects.select_for_update().get(pk=company.id)

        if scoped_idem:
            existing_pay = CustomerPayment.objects.select_for_update().filter(idempotency_key=scoped_idem).first()
            if existing_pay:
                app = existing_pay.applications.select_related("account").first()
                acc = app.account if app else ReceivableAccount.objects.filter(id=account_id, company=company).first()
                if acc and str(acc.id) != str(account_id):
                    raise ReceivableError(
                        "La clave de idempotencia ya fue utilizada en otra cuenta por cobrar.",
                        code="idempotency_conflict",
                        status_code=409,
                    )
                if q2(existing_pay.amount) != amount:
                    raise ReceivableError(
                        "La clave de idempotencia ya fue utilizada con un valor diferente.",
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

        receipt_number = _next_receipt_number(company, company.environment)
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
            reference=str(reference or "").strip()[:120],
            notes=str(notes or "").strip(),
            status=CustomerPayment.STATUS_ACTIVE,
            idempotency_key=scoped_idem,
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
                "balance_due_after": str(account.balance_due),
                "status_after": account.status,
            },
        )
        return payment, account, rev


def sync_account_statuses_for_company(company: Company) -> None:
    """Actualiza estado vencido dinámicamente al consultar cartera si cambió la fecha."""
    today = timezone.localdate()
    overdue_ids = list(
        ReceivableAccount.objects.filter(
            company=company,
            environment=company.environment,
            balance_due__gt=ZERO,
            due_date__lt=today,
        )
        .exclude(status__in=[ReceivableAccount.STATUS_OVERDUE, ReceivableAccount.STATUS_CANCELLED, ReceivableAccount.STATUS_PAID])
        .values_list("id", flat=True)
    )
    if overdue_ids:
        ReceivableAccount.objects.filter(id__in=overdue_ids).update(
            status=ReceivableAccount.STATUS_OVERDUE, updated_at=timezone.now()
        )
