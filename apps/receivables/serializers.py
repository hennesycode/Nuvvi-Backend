from __future__ import annotations

from rest_framework import serializers

from apps.receivables.models import (
    CustomerPayment,
    PaymentApplication,
    ReceivableAccount,
    ReceivableAdjustment,
    ReceivableReversal,
)
from apps.receivables.services import compute_aging_info, to_bogota_date


class ReceivableAdjustmentSerializer(serializers.ModelSerializer):
    adjustment_type_label = serializers.CharField(source="get_adjustment_type_display", read_only=True)

    class Meta:
        model = ReceivableAdjustment
        fields = [
            "id",
            "adjustment_type",
            "adjustment_type_label",
            "source_number",
            "amount",
            "refunded_amount",
            "effective_date",
            "description",
            "created_at",
        ]


class CustomerPaymentSerializer(serializers.ModelSerializer):
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    created_by_name = serializers.SerializerMethodField()
    reversed_by_name = serializers.SerializerMethodField()
    account_id = serializers.SerializerMethodField()
    invoice_number = serializers.SerializerMethodField()
    collection_shift_id = serializers.SerializerMethodField()
    collection_shift_number = serializers.SerializerMethodField()
    sale_shift_id = serializers.SerializerMethodField()
    sale_shift_number = serializers.SerializerMethodField()

    class Meta:
        model = CustomerPayment
        fields = [
            "id",
            "receipt_number",
            "customer_id",
            "customer_name",
            "customer_dni",
            "payment_date",
            "amount",
            "means_payment_id",
            "means_payment_name",
            "reference",
            "notes",
            "status",
            "status_label",
            "account_id",
            "invoice_number",
            "collection_shift_id",
            "collection_shift_number",
            "sale_shift_id",
            "sale_shift_number",
            "created_by_name",
            "reversed_at",
            "reversed_by_name",
            "reversal_reason",
            "created_at",
        ]

    def get_created_by_name(self, obj: CustomerPayment) -> str:
        u = obj.created_by
        return (getattr(u, "full_name", "") or getattr(u, "email", "")) if u else ""

    def get_reversed_by_name(self, obj: CustomerPayment) -> str:
        u = obj.reversed_by
        return (getattr(u, "full_name", "") or getattr(u, "email", "")) if u else ""

    def get_account_id(self, obj: CustomerPayment) -> str | None:
        app = obj.applications.first()
        return str(app.account_id) if app else None

    def get_invoice_number(self, obj: CustomerPayment) -> str:
        app = obj.applications.select_related("account").first()
        return app.account.source_number if app and app.account else ""

    def get_collection_shift_id(self, obj: CustomerPayment) -> str | None:
        return str(obj.collection_shift_id) if obj.collection_shift_id else None

    def get_collection_shift_number(self, obj: CustomerPayment) -> str:
        return (obj.collection_shift.shift_number or str(obj.collection_shift_id)[:8]) if obj.collection_shift_id else ""

    def get_sale_shift_id(self, obj: CustomerPayment) -> str | None:
        app = obj.applications.select_related("account__pos_sale").first()
        sale = app.account.pos_sale if app and app.account and app.account.pos_sale_id else None
        return str(sale.shift_id) if sale and sale.shift_id else None

    def get_sale_shift_number(self, obj: CustomerPayment) -> str:
        app = obj.applications.select_related("account__pos_sale__shift").first()
        sale = app.account.pos_sale if app and app.account and app.account.pos_sale_id else None
        if not sale or not sale.shift_id:
            return ""
        return sale.shift.shift_number or str(sale.shift_id)[:8]


class ReceivableAccountSerializer(serializers.ModelSerializer):
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    location_name = serializers.SerializerMethodField()
    aging = serializers.SerializerMethodField()
    net_total = serializers.SerializerMethodField()

    class Meta:
        model = ReceivableAccount
        fields = [
            "id",
            "environment",
            "invoice_id",
            "pos_sale_id",
            "source_number",
            "customer_id",
            "customer_name",
            "customer_dni",
            "location_id",
            "location_name",
            "currency",
            "issue_date",
            "due_date",
            "original_invoice_total",
            "initial_cash_paid",
            "original_amount",
            "debit_adjustments_total",
            "credit_adjustments_total",
            "net_total",
            "paid_total",
            "balance_due",
            "credit_balance",
            "status",
            "status_label",
            "aging",
            "created_at",
            "updated_at",
        ]

    def get_location_name(self, obj: ReceivableAccount) -> str:
        return obj.location.name if obj.location_id and obj.location else "Facturación directa"

    def get_aging(self, obj: ReceivableAccount) -> dict:
        return compute_aging_info(obj)

    def get_net_total(self, obj: ReceivableAccount) -> str:
        return f"{(obj.original_amount + obj.debit_adjustments_total - obj.credit_adjustments_total):.2f}"


class ReceivableAccountDetailSerializer(ReceivableAccountSerializer):
    payments = serializers.SerializerMethodField()
    adjustments = ReceivableAdjustmentSerializer(many=True, read_only=True)
    timeline = serializers.SerializerMethodField()

    class Meta(ReceivableAccountSerializer.Meta):
        fields = ReceivableAccountSerializer.Meta.fields + ["payments", "adjustments", "timeline"]

    def get_payments(self, obj: ReceivableAccount) -> list[dict]:
        apps = (
            PaymentApplication.objects.select_related("payment", "payment__created_by", "payment__reversed_by")
            .filter(account=obj)
            .order_by("-payment__payment_date", "-created_at")
        )
        return CustomerPaymentSerializer([a.payment for a in apps], many=True).data

    def get_timeline(self, obj: ReceivableAccount) -> list[dict]:
        issue_ts = obj.created_at
        issue_dt = obj.issue_date
        if obj.invoice_id and obj.invoice:
            inv_ts = obj.invoice.issued_at or obj.invoice.validated_at
            if inv_ts:
                issue_ts = inv_ts
                issue_dt = to_bogota_date(inv_ts)
        events: list[dict] = [
            {
                "type": "invoice_issued",
                "date": issue_dt.isoformat(),
                "at": issue_ts.isoformat(),
                "title": f"Factura a crédito {obj.source_number}",
                "detail": (
                    f"Total factura {obj.currency} {(obj.original_invoice_total or obj.original_amount):,.2f} · "
                    f"Pago contado inicial {obj.currency} {obj.initial_cash_paid:,.2f} · "
                    f"Saldo a crédito {obj.currency} {obj.original_amount:,.2f}"
                    if obj.initial_cash_paid and obj.initial_cash_paid > 0
                    else f"Saldo inicial por {obj.currency} {obj.original_amount:,.2f}"
                ),
                "amount": str(obj.original_amount),
                "direction": "debit",
            }
        ]
        for adj in obj.adjustments.all():
            is_credit = adj.adjustment_type in {
                ReceivableAdjustment.TYPE_CREDIT_NOTE,
                ReceivableAdjustment.TYPE_POS_RETURN,
            }
            events.append(
                {
                    "type": adj.adjustment_type,
                    "date": adj.effective_date.isoformat(),
                    "at": adj.created_at.isoformat(),
                    "title": f"{adj.get_adjustment_type_display()} {adj.source_number}".strip(),
                    "detail": adj.description,
                    "amount": str(adj.amount),
                    "direction": "credit" if is_credit else "debit",
                }
            )
        for app in PaymentApplication.objects.select_related("payment", "payment__created_by").filter(account=obj):
            p = app.payment
            events.append(
                {
                    "type": "payment",
                    "payment_id": str(p.id),
                    "date": p.payment_date.isoformat(),
                    "at": p.created_at.isoformat(),
                    "title": f"Abono {p.receipt_number} · {p.means_payment_name}",
                    "detail": p.reference or p.notes or "Pago aplicado a cartera",
                    "amount": str(p.amount),
                    "direction": "credit",
                    "status": p.status,
                }
            )
        for rev in ReceivableReversal.objects.select_related("payment", "created_by").filter(account=obj):
            events.append(
                {
                    "type": "reversal",
                    "payment_id": str(rev.payment_id),
                    "date": to_bogota_date(rev.created_at).isoformat(),
                    "at": rev.created_at.isoformat(),
                    "title": f"Reverso de {rev.payment.receipt_number}",
                    "detail": rev.reason,
                    "amount": str(rev.reversed_amount),
                    "direction": "debit",
                }
            )
        events.sort(key=lambda e: e["at"], reverse=True)
        return events


class ReceivablePaymentCreateInputSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=18, decimal_places=2)
    payment_date = serializers.DateField(required=False)
    means_payment_id = serializers.IntegerField(min_value=1, default=10)
    reference = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    notes = serializers.CharField(required=False, allow_blank=True, default="")
    idempotency_key = serializers.CharField(required=False, allow_blank=True, default="")
    collection_shift_id = serializers.UUIDField(required=False, allow_null=True)

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError("El valor del abono debe ser mayor a $ 0.")
        return value


class ReceivablePaymentReverseInputSerializer(serializers.Serializer):
    reason = serializers.CharField(min_length=4, max_length=500, trim_whitespace=True)
    reversal_shift_id = serializers.UUIDField(required=False, allow_null=True)
