from __future__ import annotations

from rest_framework import serializers

from apps.support_documents.models import (
    SupportAdjustmentNote,
    SupportAdjustmentNoteLine,
    SupportDocument,
    SupportDocumentConfig,
    SupportDocumentFile,
    SupportDocumentLine,
    SupportDocumentOperation,
    SupportDocumentTax,
    SupportDocumentWithholding,
)
from apps.support_documents.services.adjustment_notes import compute_adjustable_balance
from apps.support_documents.services.emission import (
    detect_adjustment_note_reference_discrepancy,
    is_support_record_simulated,
)


class SupportDocumentConfigSerializer(serializers.ModelSerializer):
    class Meta:
        model = SupportDocumentConfig
        fields = [
            "id",
            "environment",
            "software_id",
            "software_identification",
            "software_type_id",
            "testset_id",
            "onboarding_stage",
            "last_test_status",
            "ds_remote_id",
            "ds_resolution_number",
            "ds_prefix",
            "ds_range_from",
            "ds_range_up",
            "ds_active",
            "na_remote_id",
            "na_resolution_number",
            "na_prefix",
            "na_active",
            "auto_weekly_emission",
            "last_synced_at",
        ]


class SupportDocumentTaxSerializer(serializers.ModelSerializer):
    class Meta:
        model = SupportDocumentTax
        fields = ["id", "tax_id", "percent", "taxable_amount", "tax_amount"]


class SupportDocumentWithholdingSerializer(serializers.ModelSerializer):
    class Meta:
        model = SupportDocumentWithholding
        fields = ["id", "tax_id", "percent", "taxable_amount", "tax_amount"]


class SupportDocumentLineSerializer(serializers.ModelSerializer):
    taxes = SupportDocumentTaxSerializer(many=True, read_only=True)
    withholdings = SupportDocumentWithholdingSerializer(many=True, read_only=True)

    class Meta:
        model = SupportDocumentLine
        fields = [
            "id",
            "line_order",
            "code",
            "description",
            "quantity",
            "quantity_unit_id",
            "unit_name",
            "unit_price",
            "discount_amount",
            "line_extension_amount",
            "operation_date",
            "description_code",
            "tax_amount",
            "retention_amount",
            "taxes",
            "withholdings",
        ]


class SupportDocumentFileSerializer(serializers.ModelSerializer):
    class Meta:
        model = SupportDocumentFile
        fields = ["id", "file_type", "file_name", "mime_type", "size_bytes", "sha256_hash", "created_at"]


class SupportDocumentSerializer(serializers.ModelSerializer):
    lines = SupportDocumentLineSerializer(many=True, read_only=True)
    files = SupportDocumentFileSerializer(many=True, read_only=True)
    supplier_name = serializers.CharField(source="supplier.contact.company_name", read_only=True)
    supplier_dni = serializers.CharField(source="supplier.contact.dni", read_only=True)
    supplier_residence = serializers.CharField(source="supplier.tax_residence", read_only=True)
    adjustable_balance = serializers.SerializerMethodField()
    is_simulated = serializers.SerializerMethodField()

    class Meta:
        model = SupportDocument
        fields = [
            "id",
            "environment",
            "supplier_id",
            "supplier_name",
            "supplier_dni",
            "supplier_residence",
            "supplier_snapshot",
            "generation_mode",
            "operation_type_id",
            "operation_date",
            "issue_date",
            "due_date",
            "payment_method",
            "payment_means_id",
            "currency",
            "currency_id",
            "exchange_rate",
            "subtotal_amount",
            "discount_total",
            "tax_total",
            "retention_total",
            "total_fiscal",
            "net_commercial_total",
            "adjustable_balance",
            "resolution_number",
            "prefix",
            "internal_reference",
            "document_number",
            "fiscal_number",
            "is_simulated",
            "document_uuid",
            "remote_uuid",
            "cuds",
            "qr_url",
            "status",
            "commercial_status",
            "last_error",
            "notes",
            "created_at",
            "updated_at",
            "lines",
            "files",
        ]

    def get_adjustable_balance(self, obj: SupportDocument) -> str:
        if obj.status != SupportDocument.STATUS_VALIDATED:
            return "0.00"
        return f"{compute_adjustable_balance(obj):.2f}"

    def get_is_simulated(self, obj: SupportDocument) -> bool:
        return is_support_record_simulated(obj)


class SupportDocumentOperationSerializer(serializers.ModelSerializer):
    supplier_name = serializers.CharField(source="supplier.contact.company_name", read_only=True)
    supplier_dni = serializers.CharField(source="supplier.contact.dni", read_only=True)

    class Meta:
        model = SupportDocumentOperation
        fields = [
            "id",
            "supplier_id",
            "supplier_name",
            "supplier_dni",
            "operation_date",
            "fiscal_week",
            "deadline_date",
            "currency",
            "description",
            "code",
            "quantity",
            "unit_price",
            "subtotal_amount",
            "tax_percent",
            "tax_amount",
            "total_amount",
            "status",
            "support_document_id",
        ]


class SupportAdjustmentNoteLineSerializer(serializers.ModelSerializer):
    class Meta:
        model = SupportAdjustmentNoteLine
        fields = [
            "id",
            "source_line_id",
            "code",
            "description",
            "quantity",
            "unit_price",
            "line_extension_amount",
            "tax_amount",
            "retention_amount",
            "operation_date",
        ]


class SupportAdjustmentNoteSerializer(serializers.ModelSerializer):
    lines = SupportAdjustmentNoteLineSerializer(many=True, read_only=True)
    source_fiscal_number = serializers.CharField(source="source_document.fiscal_number", read_only=True)
    source_internal_reference = serializers.CharField(source="source_document.internal_reference", read_only=True)
    source_cuds = serializers.CharField(source="source_document.cuds", read_only=True)
    supplier_name = serializers.CharField(source="source_document.supplier.contact.company_name", read_only=True)
    is_simulated = serializers.SerializerMethodField()
    historical_discrepancy = serializers.SerializerMethodField()

    class Meta:
        model = SupportAdjustmentNote
        fields = [
            "id",
            "environment",
            "source_document_id",
            "source_fiscal_number",
            "source_internal_reference",
            "source_cuds",
            "supplier_name",
            "source_snapshot",
            "correction_type",
            "discrepancy_response_id",
            "discrepancy_description",
            "operation_type_id",
            "prefix",
            "internal_reference",
            "document_number",
            "fiscal_number",
            "is_simulated",
            "historical_discrepancy",
            "document_uuid",
            "remote_uuid",
            "cuds",
            "subtotal_amount",
            "tax_total",
            "retention_total",
            "total_fiscal",
            "status",
            "last_error",
            "notes",
            "created_at",
            "lines",
        ]

    def get_is_simulated(self, obj: SupportAdjustmentNote) -> bool:
        return is_support_record_simulated(obj)

    def get_historical_discrepancy(self, obj: SupportAdjustmentNote):
        return detect_adjustment_note_reference_discrepancy(obj)
