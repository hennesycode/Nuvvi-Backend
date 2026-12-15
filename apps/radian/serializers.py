from __future__ import annotations

from rest_framework import serializers

from apps.radian.models import (
    RadianCompanyConfig,
    RadianDeadline,
    RadianDocument,
    RadianDocumentFile,
    RadianEvent,
    RadianEventAttempt,
    RadianImportItem,
    RadianImportJob,
    RadianMailboxMessage,
    RadianReceptionPerson,
)
from apps.radian.services.event_rules import get_available_actions


class RadianCompanyConfigSerializer(serializers.ModelSerializer):
    class Meta:
        model = RadianCompanyConfig
        fields = [
            "id",
            "environment",
            "is_enabled",
            "send_events_auto",
            "mailbox_address",
            "mailbox_provisioned",
            "default_reception_person_uuid",
            "active_event_numbering_id",
            "active_event_prefix",
            "active_event_resolution_number",
            "last_plan_status",
            "last_plan_message",
            "last_mailbox_quota",
            "last_synced_at",
        ]


class RadianReceptionPersonSerializer(serializers.ModelSerializer):
    full_name = serializers.ReadOnlyField()

    class Meta:
        model = RadianReceptionPerson
        fields = [
            "id",
            "matias_uuid",
            "identity_document_id",
            "identity_document_name",
            "dni",
            "dv",
            "first_name",
            "last_name",
            "full_name",
            "email",
            "job_title",
            "department",
            "is_default",
            "is_active",
            "created_at",
        ]


class RadianEventAttemptSerializer(serializers.ModelSerializer):
    class Meta:
        model = RadianEventAttempt
        fields = [
            "id",
            "attempt_number",
            "source",
            "http_status",
            "outcome",
            "error_code",
            "error_message",
            "created_at",
        ]


class RadianEventSerializer(serializers.ModelSerializer):
    attempts = RadianEventAttemptSerializer(many=True, read_only=True)

    class Meta:
        model = RadianEvent
        fields = [
            "id",
            "event_code",
            "matias_event_id",
            "event_number",
            "cude",
            "status",
            "claim_code",
            "notes",
            "reception_person_uuid",
            "dian_status_code",
            "dian_status_message",
            "event_at",
            "send_mail_count",
            "last_error_code",
            "last_error_message",
            "created_at",
            "updated_at",
            "attempts",
        ]


class RadianDocumentFileSerializer(serializers.ModelSerializer):
    class Meta:
        model = RadianDocumentFile
        fields = [
            "id",
            "matias_file_id",
            "file_type",
            "file_name",
            "mime_type",
            "size_bytes",
            "sha256_hash",
            "created_at",
        ]


class RadianDeadlineSerializer(serializers.ModelSerializer):
    class Meta:
        model = RadianDeadline
        fields = [
            "id",
            "goods_receipt_at",
            "deadline_at",
            "status",
        ]


class RadianDocumentSerializer(serializers.ModelSerializer):
    events = RadianEventSerializer(many=True, read_only=True)
    files = RadianDocumentFileSerializer(many=True, read_only=True)
    deadline = RadianDeadlineSerializer(read_only=True)
    available_actions = serializers.SerializerMethodField()

    class Meta:
        model = RadianDocument
        fields = [
            "id",
            "environment",
            "direction",
            "matias_reception_id",
            "cufe_cude",
            "document_type_code",
            "folio",
            "issue_date",
            "due_date",
            "payment_form",
            "payment_means_code",
            "currency",
            "subtotal_amount",
            "tax_amount",
            "total_amount",
            "issuer_nit",
            "issuer_name",
            "issuer_email",
            "receiver_nit",
            "receiver_name",
            "origin",
            "import_status",
            "status_reason",
            "radian_state",
            "is_credit_eligible",
            "last_synced_at",
            "created_at",
            "events",
            "files",
            "deadline",
            "available_actions",
        ]

    def get_available_actions(self, obj: RadianDocument):
        return get_available_actions(obj)


class RadianMailboxMessageSerializer(serializers.ModelSerializer):
    document_folio = serializers.CharField(source="document.folio", read_only=True, default="")

    class Meta:
        model = RadianMailboxMessage
        fields = [
            "id",
            "matias_message_id",
            "from_email",
            "to_email",
            "subject",
            "status",
            "received_at",
            "processed_at",
            "has_attachments",
            "error_message",
            "reason_code",
            "is_held",
            "can_retry",
            "document_id",
            "document_folio",
        ]


class RadianImportItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = RadianImportItem
        fields = ["id", "row_number", "cufe_cude", "status", "reason_code", "message", "document_id"]


class RadianImportJobSerializer(serializers.ModelSerializer):
    items = RadianImportItemSerializer(many=True, read_only=True)

    class Meta:
        model = RadianImportJob
        fields = [
            "id",
            "import_type",
            "status",
            "total_rows",
            "queued_count",
            "skipped_count",
            "cash_count",
            "error_count",
            "created_at",
            "items",
        ]
