from __future__ import annotations

import json

from django.core.management.base import BaseCommand
from django.db.models import Q

from apps.invoicing.models import (
    ElectronicNote,
    ElectronicNoteEmissionAttempt,
    InvoiceEmissionAttempt,
    SalesInvoice,
)
from apps.radian.models import RadianEvent
from apps.support_documents.models import SupportAdjustmentNote, SupportDocument


class Command(BaseCommand):
    help = "Diagnóstico no destructivo de integridad fiscal histórica (FEV, NC/ND, DS/NA, RADIAN)."

    def handle(self, *args, **options):
        report = {
            "invoices_uncertain_or_sending": SalesInvoice.objects.filter(
                status__in=[SalesInvoice.STATUS_SENDING, SalesInvoice.STATUS_UNCERTAIN]
            ).count(),
            "invoices_validated_missing_cufe_or_number": SalesInvoice.objects.filter(
                status=SalesInvoice.STATUS_VALIDATED
            )
            .filter(Q(cufe="") | Q(fiscal_number=""))
            .count(),
            "invoices_quota_reserved_not_validated": SalesInvoice.objects.filter(
                quota_state="reserved"
            )
            .exclude(status__in=[SalesInvoice.STATUS_PREPARED, SalesInvoice.STATUS_SENDING, SalesInvoice.STATUS_UNCERTAIN])
            .count(),
            "invoices_inventory_pending_after_validation": SalesInvoice.objects.filter(
                status=SalesInvoice.STATUS_VALIDATED, inventory_state="reserved"
            ).count(),
            "invoice_attempts_stuck": InvoiceEmissionAttempt.objects.filter(
                status__in=[InvoiceEmissionAttempt.STATUS_QUEUED, InvoiceEmissionAttempt.STATUS_SENDING]
            ).count(),
            "notes_uncertain_or_sending": ElectronicNote.objects.filter(
                status__in=[ElectronicNote.STATUS_SENDING, ElectronicNote.STATUS_PENDING, ElectronicNote.STATUS_UNCERTAIN]
            ).count(),
            "notes_validated_missing_cude": ElectronicNote.objects.filter(
                status=ElectronicNote.STATUS_VALIDATED, cude=""
            ).count(),
            "note_attempts_stuck": ElectronicNoteEmissionAttempt.objects.filter(
                status__in=[ElectronicNoteEmissionAttempt.STATUS_QUEUED, ElectronicNoteEmissionAttempt.STATUS_SENDING]
            ).count(),
            "support_docs_verifying_or_processing": SupportDocument.objects.filter(
                status__in=[SupportDocument.STATUS_PROCESSING, SupportDocument.STATUS_VERIFYING]
            ).count(),
            "support_docs_validated_missing_cuds": SupportDocument.objects.filter(
                status=SupportDocument.STATUS_VALIDATED, cuds=""
            ).count(),
            "adjustment_notes_verifying_or_processing": SupportAdjustmentNote.objects.filter(
                status__in=[SupportDocument.STATUS_PROCESSING, SupportDocument.STATUS_VERIFYING]
            ).count(),
            "radian_events_processing_or_unknown": RadianEvent.objects.filter(
                status__in=[RadianEvent.STATUS_PROCESSING, RadianEvent.STATUS_UNKNOWN]
            ).count(),
        }
        self.stdout.write(json.dumps(report, indent=2, ensure_ascii=False))
