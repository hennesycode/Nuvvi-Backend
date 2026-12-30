# Generated to repair business dates that were stored using UTC .date() before America/Bogota conversion.
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db import migrations
from django.utils import timezone

BOGOTA_TZ = ZoneInfo("America/Bogota")
ZERO = Decimal("0.00")


def _to_bogota_date(value):
    dt = value
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return timezone.localtime(dt, BOGOTA_TZ).date()


def fix_bogota_business_dates(apps, schema_editor):
    ReceivableAccount = apps.get_model("receivables", "ReceivableAccount")
    ReceivableAdjustment = apps.get_model("receivables", "ReceivableAdjustment")
    SalesInvoice = apps.get_model("invoicing", "SalesInvoice")
    SalesInvoicePayment = apps.get_model("invoicing", "SalesInvoicePayment")
    ElectronicNote = apps.get_model("invoicing", "ElectronicNote")
    PosReturn = apps.get_model("pos", "PosReturn")

    today = _to_bogota_date(timezone.now())

    for acc in ReceivableAccount.objects.exclude(invoice_id__isnull=True).iterator():
        inv = SalesInvoice.objects.filter(pk=acc.invoice_id).first()
        if not inv:
            continue
        ts = inv.issued_at or inv.validated_at
        if not ts or not isinstance(ts, datetime):
            continue
        expected_issue_date = _to_bogota_date(ts)
        if acc.issue_date == expected_issue_date:
            continue

        has_explicit_due = bool(inv.credit_due_date) or SalesInvoicePayment.objects.filter(
            invoice_id=inv.id, payment_method_id=2, due_date__isnull=False
        ).exists()
        update_fields = ["issue_date", "updated_at"]
        acc.issue_date = expected_issue_date
        if not has_explicit_due:
            days = int(inv.credit_days if inv.credit_days is not None else 30)
            acc.due_date = expected_issue_date + timedelta(days=max(days, 0))
            update_fields.append("due_date")
            if acc.status != "cancelled":
                if acc.balance_due <= ZERO:
                    acc.status = "paid"
                elif acc.due_date < today:
                    acc.status = "overdue"
                elif acc.paid_total > ZERO or acc.credit_adjustments_total > ZERO:
                    acc.status = "partial"
                else:
                    acc.status = "pending"
                update_fields.append("status")
        acc.save(update_fields=update_fields)

    for adj in ReceivableAdjustment.objects.all().iterator():
        src_key = str(adj.source_key or "")
        expected_date = None
        if src_key.startswith("note:"):
            note_id = src_key.split(":", 1)[1]
            note = ElectronicNote.objects.filter(pk=note_id).first()
            if note and note.validated_at:
                expected_date = _to_bogota_date(note.validated_at)
        elif src_key.startswith("pos_return:"):
            ret_id = src_key.split(":", 1)[1]
            ret = PosReturn.objects.filter(pk=ret_id).first()
            if ret and ret.fiscal_validated_at:
                expected_date = _to_bogota_date(ret.fiscal_validated_at)
        if expected_date and adj.effective_date != expected_date:
            adj.effective_date = expected_date
            adj.save(update_fields=["effective_date"])


class Migration(migrations.Migration):

    dependencies = [
        ("receivables", "0003_reconcile_historical_credit_invoices"),
    ]

    operations = [
        migrations.RunPython(fix_bogota_business_dates, migrations.RunPython.noop),
    ]
