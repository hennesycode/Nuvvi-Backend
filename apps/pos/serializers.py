from __future__ import annotations

from decimal import Decimal

from django.db.models import Sum
from rest_framework import serializers

from apps.pos.models import PosCashMovement, PosConfig, PosEstablishment, PosPaymentMethod, PosRefund, PosRegister, PosSalePayment, PosShift


class PosConfigSerializer(serializers.ModelSerializer):
    class Meta:
        model = PosConfig
        fields = [
            "id",
            "environment",
            "default_document_mode",
            "pos_resolution_number",
            "pos_prefix",
            "fev_resolution_number",
            "fev_prefix",
            "default_customer",
            "software_owner_name",
            "software_company_name",
            "software_name",
            "thermal_paper_width_mm",
            "print_paper_size",
            "print_trade_name",
            "print_address",
            "print_contact_info",
            "print_footer_message",
            "print_show_cashier",
            "print_show_payment_methods",
            "print_margin_mm",
            "print_font_size_px",
            "print_logo_asset",
            "auto_print_receipt",
            "require_open_shift",
            "updated_at",
        ]
        read_only_fields = ["id", "environment", "updated_at"]


class PosEstablishmentSerializer(serializers.ModelSerializer):
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True, default="")
    location_name = serializers.CharField(source="default_location.name", read_only=True, default="")
    registers_count = serializers.IntegerField(source="registers.count", read_only=True)

    class Meta:
        model = PosEstablishment
        fields = [
            "id",
            "environment",
            "name",
            "code",
            "address",
            "city_id",
            "city_name",
            "phone",
            "warehouse",
            "warehouse_name",
            "default_location",
            "location_name",
            "is_default",
            "is_active",
            "registers_count",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "environment", "created_at", "updated_at"]


class PosRegisterSerializer(serializers.ModelSerializer):
    establishment_name = serializers.CharField(source="establishment.name", read_only=True)
    location_name = serializers.CharField(source="location.name", read_only=True, default="")
    open_shift_id = serializers.SerializerMethodField()

    class Meta:
        model = PosRegister
        fields = [
            "id",
            "environment",
            "establishment",
            "establishment_name",
            "location",
            "location_name",
            "name",
            "terminal_number",
            "cashier_type",
            "sales_code_prefix",
            "resolution_number",
            "prefix",
            "is_active",
            "open_shift_id",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "environment", "created_at", "updated_at"]

    def get_open_shift_id(self, obj: PosRegister):
        s = obj.shifts.filter(status=PosShift.STATUS_OPEN).values_list("id", flat=True).first()
        return str(s) if s else None


class PosCashMovementSerializer(serializers.ModelSerializer):
    created_by_email = serializers.CharField(source="created_by.email", read_only=True)

    class Meta:
        model = PosCashMovement
        fields = ["id", "movement_type", "amount", "reason", "created_by_email", "created_at"]


class PosShiftSerializer(serializers.ModelSerializer):
    register_name = serializers.CharField(source="register.name", read_only=True)
    terminal_number = serializers.CharField(source="register.terminal_number", read_only=True)
    establishment_name = serializers.CharField(source="register.establishment.name", read_only=True)
    cashier_email = serializers.CharField(source="cashier.email", read_only=True)
    cash_movements = PosCashMovementSerializer(many=True, read_only=True)
    payment_breakdown = serializers.SerializerMethodField()

    class Meta:
        model = PosShift
        fields = [
            "id",
            "environment",
            "register",
            "register_name",
            "terminal_number",
            "establishment_name",
            "cashier",
            "cashier_email",
            "status",
            "opened_at",
            "closed_at",
            "opening_cash_amount",
            "expected_cash_amount",
            "counted_cash_amount",
            "cash_difference",
            "opening_notes",
            "closing_notes",
            "cash_movements",
            "payment_breakdown",
        ]

    def get_payment_breakdown(self, obj: PosShift) -> dict[str, str]:
        payments = obj.payments.filter(status=PosSalePayment.STATUS_REGISTERED)
        cash_sales = payments.filter(affects_cash_drawer=True).aggregate(t=Sum("applied_amount"))["t"] or Decimal("0.00")
        card_sales = payments.filter(category=PosPaymentMethod.CATEGORY_CARD).aggregate(t=Sum("applied_amount"))["t"] or Decimal("0.00")
        transfer_sales = payments.filter(category=PosPaymentMethod.CATEGORY_TRANSFER).aggregate(t=Sum("applied_amount"))["t"] or Decimal("0.00")
        other_sales = (
            payments.filter(affects_cash_drawer=False)
            .exclude(category__in=[PosPaymentMethod.CATEGORY_CARD, PosPaymentMethod.CATEGORY_TRANSFER])
            .aggregate(t=Sum("applied_amount"))["t"]
            or Decimal("0.00")
        )
        manual_in = (
            obj.cash_movements.filter(movement_type=PosCashMovement.TYPE_CASH_IN).aggregate(t=Sum("amount"))["t"]
            or Decimal("0.00")
        )
        manual_out = (
            obj.cash_movements.filter(movement_type=PosCashMovement.TYPE_CASH_OUT).aggregate(t=Sum("amount"))["t"]
            or Decimal("0.00")
        )
        cash_refunds = (
            PosRefund.objects.filter(
                shift=obj, status=PosRefund.STATUS_COMPLETED, affects_cash_drawer=True
            ).aggregate(t=Sum("amount"))["t"]
            or Decimal("0.00")
        )
        return {
            "cash_sales_net": f"{cash_sales:.2f}",
            "card_sales_total": f"{card_sales:.2f}",
            "transfer_sales_total": f"{transfer_sales:.2f}",
            "other_sales_total": f"{other_sales:.2f}",
            "manual_cash_in": f"{manual_in:.2f}",
            "manual_cash_out": f"{manual_out:.2f}",
            "cash_refunds_total": f"{cash_refunds:.2f}",
        }


class PosPaymentMethodSerializer(serializers.ModelSerializer):
    payment_method_id = serializers.IntegerField(source="fiscal_payment_method_id", read_only=True)

    class Meta:
        model = PosPaymentMethod
        fields = [
            "id",
            "environment",
            "name",
            "code",
            "category",
            "payment_method_id",
            "means_payment_id",
            "means_payment_name",
            "affects_cash_drawer",
            "requires_reference",
            "is_active",
            "sort_order",
        ]
