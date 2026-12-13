from decimal import Decimal
from rest_framework import serializers
from .models import StockBalance, StockMovement, StockMovementLine


class StockMovementLineSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="variant.product.name", read_only=True)
    variant_sku = serializers.CharField(source="variant.sku", read_only=True)

    class Meta:
        model = StockMovementLine
        fields = ["id", "variant", "product_name", "variant_sku", "location", "quantity", "balance_before", "balance_after"]
        read_only_fields = fields


class StockMovementSerializer(serializers.ModelSerializer):
    lines = StockMovementLineSerializer(many=True, read_only=True)
    reversal_of_sequence = serializers.IntegerField(source="reversal_of.sequence", read_only=True, allow_null=True)

    class Meta:
        model = StockMovement
        fields = ["id", "sequence", "movement_type", "status", "reason", "reference", "observations", "reversal_of", "reversal_of_sequence", "created_by", "confirmed_by", "created_at", "confirmed_at", "lines"]
        read_only_fields = fields


class StockBalanceSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="variant.product.name", read_only=True)
    variant_sku = serializers.CharField(source="variant.sku", read_only=True)

    class Meta:
        model = StockBalance
        fields = ["id", "variant", "product_name", "variant_sku", "location", "quantity", "updated_at"]
        read_only_fields = fields


class StockMovementSummarySerializer(serializers.ModelSerializer):
    reversal_of_sequence = serializers.IntegerField(source="reversal_of.sequence", read_only=True, allow_null=True)

    class Meta:
        model = StockMovement
        fields = ["id", "sequence", "movement_type", "status", "reason", "reference", "observations",
                  "reversal_of", "reversal_of_sequence", "created_by", "confirmed_by", "created_at", "confirmed_at"]
        read_only_fields = fields


class StockKardexLineSerializer(serializers.ModelSerializer):
    movement = StockMovementSummarySerializer(read_only=True)
    signed_quantity = serializers.DecimalField(max_digits=18, decimal_places=3, read_only=True)

    class Meta:
        model = StockMovementLine
        fields = ["id", "movement", "variant", "location", "quantity", "signed_quantity", "balance_before", "balance_after"]
        read_only_fields = fields


class StockKardexResponseSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = StockKardexLineSerializer(many=True)
    opening_balance = serializers.DecimalField(max_digits=18, decimal_places=3)
    total_entries = serializers.DecimalField(max_digits=18, decimal_places=3)
    total_exits = serializers.DecimalField(max_digits=18, decimal_places=3)
    closing_balance = serializers.DecimalField(max_digits=18, decimal_places=3)
    current_balance = serializers.DecimalField(max_digits=18, decimal_places=3)


class StockLineInputSerializer(serializers.Serializer):
    variant = serializers.IntegerField(min_value=1)
    location = serializers.IntegerField(min_value=1)
    quantity = serializers.DecimalField(max_digits=18, decimal_places=3, min_value=Decimal("0.001"))


class StockMovementInputSerializer(serializers.Serializer):
    idempotency_key = serializers.UUIDField()
    movement_type = serializers.ChoiceField(choices=[StockMovement.INITIAL, StockMovement.IN, StockMovement.OUT])
    reason = serializers.CharField(max_length=255, allow_blank=False, trim_whitespace=True)
    reference = serializers.CharField(max_length=120, required=False, allow_blank=True)
    observations = serializers.CharField(required=False, allow_blank=True)
    lines = StockLineInputSerializer(many=True, allow_empty=False)

    def validate(self, attrs):
        extra = set(self.initial_data) - set(self.fields)
        if extra:
            raise serializers.ValidationError({key: "Campo no permitido." for key in extra})
        return attrs


class StockReversalInputSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=255, allow_blank=False, trim_whitespace=True)
