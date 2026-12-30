# Generated for automatic, idempotent reconciliation of historical validated credit invoices.
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db import migrations
from django.db.models import Sum
from django.utils import timezone

Q2 = Decimal("0.01")
ZERO = Decimal("0.00")
METHOD_CASH = 1
METHOD_CREDIT = 2


def _q2(value) -> Decimal:
    return Decimal(str(value or "0")).quantize(Q2, rounding=ROUND_HALF_UP)


def _compute_credit_breakdown(invoice, payments: list) -> dict:
    invoice_total = _q2(invoice.total)
    if not payments:
        if invoice.payment_terms == "credit" and invoice_total > ZERO:
            return {
                "is_credit": True,
                "original_invoice_total": invoice_total,
                "initial_cash_paid": ZERO,
                "credit_amount": invoice_total,
                "credit_due_date": invoice.credit_due_date,
                "credit_days": invoice.credit_days,
            }
        return {"is_credit": False}

    cash_total = _q2(sum((_q2(p.value_paid) for p in payments if p.payment_method_id == METHOD_CASH), ZERO))
    credit_rows = [p for p in payments if p.payment_method_id == METHOD_CREDIT]
    credit_total = _q2(sum((_q2(p.value_paid) for p in credit_rows), ZERO))
    remaining_after_cash = max(ZERO, _q2(invoice_total - cash_total))

    if credit_rows:
        claimable = min(remaining_after_cash, credit_total) if cash_total > ZERO else min(invoice_total, credit_total)
        if claimable <= ZERO:
            return {"is_credit": False}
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

    if invoice.payment_terms == "credit" and remaining_after_cash > ZERO:
        return {
            "is_credit": True,
            "original_invoice_total": invoice_total,
            "initial_cash_paid": min(cash_total, invoice_total),
            "credit_amount": remaining_after_cash,
            "credit_due_date": invoice.credit_due_date,
            "credit_days": invoice.credit_days,
        }
    return {"is_credit": False}


def _recompute_account(ReceivableAdjustment, PaymentApplication, account, today) -> None:
    debit_total = _q2(
        ReceivableAdjustment.objects.filter(account=account, adjustment_type="debit_note").aggregate(s=Sum("amount"))["s"]
        or ZERO
    )
    credit_total = _q2(
        ReceivableAdjustment.objects.filter(
            account=account, adjustment_type__in=["credit_note", "pos_return"]
        ).aggregate(s=Sum("amount"))["s"]
        or ZERO
    )
    paid_total = _q2(
        PaymentApplication.objects.filter(account=account, is_reversed=False).aggregate(s=Sum("amount"))["s"] or ZERO
    )
    net = _q2(_q2(account.original_amount) + debit_total - credit_total - paid_total)
    if net > ZERO:
        balance_due = net
        credit_balance = ZERO
    else:
        balance_due = ZERO
        credit_balance = _q2(abs(net))

    if account.status == "cancelled":
        status = "cancelled"
    elif balance_due <= ZERO:
        status = "paid"
    elif account.due_date and account.due_date < today:
        status = "overdue"
    elif paid_total > ZERO or credit_total > ZERO:
        status = "partial"
    else:
        status = "pending"

    account.debit_adjustments_total = debit_total
    account.credit_adjustments_total = credit_total
    account.paid_total = paid_total
    account.balance_due = balance_due
    account.credit_balance = credit_balance
    account.status = status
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


def reconcile_historical_credit_invoices_migration(apps, schema_editor):
    SalesInvoice = apps.get_model("invoicing", "SalesInvoice")
    SalesInvoicePayment = apps.get_model("invoicing", "SalesInvoicePayment")
    ElectronicNote = apps.get_model("invoicing", "ElectronicNote")
    PosReturn = apps.get_model("pos", "PosReturn")
    ReceivableAccount = apps.get_model("receivables", "ReceivableAccount")
    ReceivableAdjustment = apps.get_model("receivables", "ReceivableAdjustment")
    PaymentApplication = apps.get_model("receivables", "PaymentApplication")
    ReceivableSyncIssue = apps.get_model("receivables", "ReceivableSyncIssue")

    now = timezone.now()
    today = timezone.localdate()

    validated_invoices = SalesInvoice.objects.filter(status="validated").order_by("issued_at", "created_at")
    for inv in validated_invoices.iterator():
        idem_key = f"invoice:{inv.id}"
        payments = list(SalesInvoicePayment.objects.filter(invoice_id=inv.id))
        bd = _compute_credit_breakdown(inv, payments)
        if not bd["is_credit"]:
            continue

        account = ReceivableAccount.objects.filter(idempotency_key=idem_key).first()
        if account is None:
            issue_dt = timezone.localtime(inv.issued_at or inv.validated_at or now).date()
            if bd["credit_due_date"]:
                due_dt = bd["credit_due_date"]
            else:
                days = int(bd["credit_days"] if bd["credit_days"] is not None else 30)
                due_dt = issue_dt + timedelta(days=max(days, 0))
            principal = bd["credit_amount"]
            account = ReceivableAccount.objects.create(
                company_id=inv.company_id,
                environment=inv.environment,
                location_id=inv.location_id,
                customer_id=inv.customer_id,
                customer_name=inv.customer_name,
                customer_dni=inv.customer_dni,
                invoice_id=inv.id,
                source_number=inv.fiscal_number or f"{inv.prefix or ''}{inv.number or ''}" or str(inv.id)[:12],
                currency=inv.currency or "COP",
                issue_date=issue_dt,
                due_date=due_dt,
                original_invoice_total=bd["original_invoice_total"],
                initial_cash_paid=bd["initial_cash_paid"],
                original_amount=principal,
                balance_due=principal,
                status="overdue" if due_dt < today else "pending",
                idempotency_key=idem_key,
            )

        ReceivableSyncIssue.objects.filter(source_key=idem_key, status="pending").update(
            status="resolved", resolved_at=now, updated_at=now
        )

        # Aplicar notas crédito / débito validadas asociadas de forma idempotente.
        notes = ElectronicNote.objects.filter(
            company_id=inv.company_id,
            environment=inv.environment,
            source_invoice_id=inv.id,
            status="validated",
        )
        for note in notes:
            note_key = f"note:{note.id}"
            if not ReceivableAdjustment.objects.filter(source_key=note_key).exists():
                adj_type = "credit_note" if note.note_type == "credit" else "debit_note"
                eff_dt = timezone.localtime(note.validated_at or now).date()
                ReceivableAdjustment.objects.create(
                    account=account,
                    adjustment_type=adj_type,
                    source_key=note_key,
                    source_number=note.fiscal_number or f"{note.prefix or ''}{note.number or ''}" or str(note.id)[:12],
                    amount=_q2(note.total),
                    effective_date=eff_dt,
                    description=(note.correction_name or note.notes or adj_type)[:255],
                )
            ReceivableSyncIssue.objects.filter(source_key=note_key, status="pending").update(
                status="resolved", resolved_at=now, updated_at=now
            )

        # Aplicar devoluciones POS aceptadas sin ElectronicNote vinculada (evita doble conteo).
        pos_returns = PosReturn.objects.filter(
            company_id=inv.company_id,
            environment=inv.environment,
            original_sale__sales_invoice_id=inv.id,
            electronic_note__isnull=True,
            fiscal_status="accepted",
        )
        for ret in pos_returns:
            ret_key = f"pos_return:{ret.id}"
            if not ReceivableAdjustment.objects.filter(source_key=ret_key).exists():
                eff_dt = timezone.localtime(ret.fiscal_validated_at or now).date()
                ReceivableAdjustment.objects.create(
                    account=account,
                    adjustment_type="pos_return",
                    source_key=ret_key,
                    source_number=ret.fiscal_number or ret.return_number or str(ret.id)[:12],
                    amount=_q2(ret.total),
                    effective_date=eff_dt,
                    description=(ret.reason_label or "Devolución POS")[:255],
                )
            ReceivableSyncIssue.objects.filter(source_key=ret_key, status="pending").update(
                status="resolved", resolved_at=now, updated_at=now
            )

        _recompute_account(ReceivableAdjustment, PaymentApplication, account, today)


class Migration(migrations.Migration):

    dependencies = [
        ("receivables", "0002_customerpayment_request_fingerprint_and_more"),
    ]

    operations = [
        migrations.RunPython(reconcile_historical_credit_invoices_migration, migrations.RunPython.noop),
    ]
