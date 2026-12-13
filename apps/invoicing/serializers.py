from rest_framework import serializers

from .models import SalesInvoice


class SalesInvoiceSerializer(serializers.ModelSerializer):
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    display_number = serializers.CharField(read_only=True)

    class Meta:
        model = SalesInvoice
        fields = [
            "id", "status", "status_label", "prefix", "number", "display_number",
            "customer_name", "customer_dni", "currency", "total", "issued_at",
            "document_uuid", "created_at", "updated_at",
        ]
        read_only_fields = fields
