from decimal import Decimal
from rest_framework import serializers
from . import domain
from .models import StockBalance, StockMovement, StockMovementLine


def location_path(location) -> str:
    if not location:
        return ""
    parts = [location.name] + [ancestor.name for ancestor in domain.ancestors_of(location)]
    return f"{location.warehouse.name} > " + " > ".join(reversed(parts))


class StockMovementLineSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="variant.product.name", read_only=True)
    variant_sku = serializers.CharField(source="variant.sku", read_only=True)

    class Meta:
        model = StockMovementLine
        fields = ["id", "variant", "product_name", "variant_sku", "location", "direction", "quantity", "balance_before", "balance_after"]
        read_only_fields = fields


class StockMovementSerializer(serializers.ModelSerializer):
    lines = StockMovementLineSerializer(many=True, read_only=True)
    reversal_of_sequence = serializers.IntegerField(source="reversal_of.sequence", read_only=True, allow_null=True)

    class Meta:
        model = StockMovement
        fields = ["id", "sequence", "movement_type", "status", "reason", "reference", "observations", "reversal_of", "reversal_of_sequence", "source_location", "destination_location", "created_by", "confirmed_by", "created_at", "confirmed_at", "lines"]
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
                  "reversal_of", "reversal_of_sequence", "source_location", "destination_location",
                  "created_by", "confirmed_by", "created_at", "confirmed_at"]
        read_only_fields = fields


class StockKardexLineSerializer(serializers.ModelSerializer):
    movement = StockMovementSummarySerializer(read_only=True)
    signed_quantity = serializers.DecimalField(max_digits=18, decimal_places=3, read_only=True)

    class Meta:
        model = StockMovementLine
        fields = ["id", "movement", "variant", "location", "direction", "quantity", "signed_quantity", "balance_before", "balance_after"]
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


class StockTransferLineInputSerializer(serializers.Serializer):
    variant = serializers.IntegerField(min_value=1)
    quantity = serializers.DecimalField(max_digits=18, decimal_places=3, min_value=Decimal("0.001"))


class StockTransferInputSerializer(serializers.Serializer):
    idempotency_key = serializers.UUIDField()
    source_location = serializers.IntegerField(min_value=1)
    destination_location = serializers.IntegerField(min_value=1)
    reason = serializers.CharField(max_length=255, allow_blank=False, trim_whitespace=True)
    reference = serializers.CharField(max_length=120, required=False, allow_blank=True)
    observations = serializers.CharField(required=False, allow_blank=True)
    lines = StockTransferLineInputSerializer(many=True, allow_empty=False)

    def validate(self, attrs):
        extra = set(self.initial_data) - set(self.fields)
        if extra:
            raise serializers.ValidationError({key: "Campo no permitido." for key in extra})
        if attrs["source_location"] == attrs["destination_location"]:
            raise serializers.ValidationError({"destination_location": "El destino debe ser distinto del origen."})
        variants = [line["variant"] for line in attrs["lines"]]
        if len(variants) != len(set(variants)):
            raise serializers.ValidationError({"lines": "No repitas la misma variante en un traslado."})
        return attrs


class StockTransferLineSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="variant.product.name", read_only=True)
    variant_sku = serializers.CharField(source="variant.sku", read_only=True)
    location_path = serializers.SerializerMethodField()

    class Meta:
        model = StockMovementLine
        fields = ["id", "variant", "product_name", "variant_sku", "location", "location_path", "direction", "quantity", "balance_before", "balance_after"]
        read_only_fields = fields

    def get_location_path(self, obj) -> str:
        return location_path(obj.location)


class StockTransferSerializer(serializers.ModelSerializer):
    source_location_path = serializers.SerializerMethodField()
    destination_location_path = serializers.SerializerMethodField()
    reversal_of_sequence = serializers.IntegerField(source="reversal_of.sequence", read_only=True, allow_null=True)
    reference_count = serializers.SerializerMethodField()
    total_quantity = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()
    lines = StockTransferLineSerializer(many=True, read_only=True)

    class Meta:
        model = StockMovement
        fields = [
            "id", "sequence", "status", "reason", "reference", "observations",
            "source_location", "source_location_path",
            "destination_location", "destination_location_path",
            "reference_count", "total_quantity", "created_by", "created_by_name",
            "confirmed_by", "created_at", "confirmed_at", "reversal_of",
            "reversal_of_sequence", "lines",
        ]
        read_only_fields = fields

    def get_source_location_path(self, obj) -> str:
        return location_path(obj.source_location)

    def get_destination_location_path(self, obj) -> str:
        return location_path(obj.destination_location)

    def _out_lines(self, obj):
        return [line for line in obj.lines.all() if line.direction == StockMovementLine.DIRECTION_OUT]

    def get_reference_count(self, obj) -> int:
        return len(self._out_lines(obj))

    def get_total_quantity(self, obj) -> str:
        total = sum((line.quantity for line in self._out_lines(obj)), Decimal("0"))
        return format(total, ".3f")

    def get_created_by_name(self, obj) -> str:
        user = obj.created_by
        return (user.full_name or user.email) if user else ""
