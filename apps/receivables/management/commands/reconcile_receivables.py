from __future__ import annotations

import json
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.companies.models import Company
from apps.invoicing.models import ElectronicNote, SalesInvoice
from apps.pos.models import PosReturn
from apps.receivables.models import ReceivableAccount, ReceivableSyncIssue
from apps.receivables.services import (
    apply_electronic_note_to_receivable,
    apply_pos_return_to_receivable,
    compute_invoice_credit_breakdown,
    ensure_receivable_for_invoice,
    retry_pending_sync_issues,
)


class Command(BaseCommand):
    help = (
        "Concilia fallos pendientes de sincronización de cartera y reporta facturas históricas a crédito "
        "sin cuenta por cobrar para revisión manual (no asume que toda deuda histórica sigue pendiente)."
    )

    def add_arguments(self, parser):
        parser.add_argument("--company-id", type=str, default="", help="Filtra por ID de empresa.")
        parser.add_argument(
            "--environment",
            type=str,
            default="sandbox",
            choices=["sandbox", "production"],
            help="Ambiente objetivo (por defecto: sandbox).",
        )
        parser.add_argument(
            "--include-invoice-ids",
            type=str,
            default="",
            help="Lista separada por comas de IDs de facturas históricas revisadas manualmente para crear su cuenta.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Ejecuta recuperación de sync_issues (y las facturas explícitamente listadas). Por defecto es --dry-run.",
        )

    def handle(self, *args, **options):
        environment = options["environment"]
        apply_changes = bool(options["apply"])
        company_id = str(options.get("company_id") or "").strip()
        explicit_ids = {
            x.strip() for x in str(options.get("include_invoice_ids") or "").split(",") if x.strip()
        }

        companies = Company.objects.filter(environment=environment)
        if company_id:
            companies = companies.filter(id=company_id)
        company_list = list(companies)
        if not company_list:
            raise CommandError(f"No se encontraron empresas en '{environment}'.")

        report: dict[str, Any] = {
            "mode": "apply" if apply_changes else "dry_run",
            "environment": environment,
            "generated_at": timezone.now().isoformat(),
            "pending_sync_issues": 0,
            "sync_retry_result": None,
            "historical_review_required": [],
            "explicit_created": [],
        }

        for company in company_list:
            pending_issues = ReceivableSyncIssue.objects.filter(
                company=company, environment=environment, status=ReceivableSyncIssue.STATUS_PENDING
            ).count()
            report["pending_sync_issues"] += pending_issues

            if apply_changes and pending_issues > 0:
                report["sync_retry_result"] = retry_pending_sync_issues(company=company, environment=environment)

            existing_inv_ids = set(
                ReceivableAccount.objects.filter(company=company, environment=environment)
                .exclude(invoice_id__isnull=True)
                .values_list("invoice_id", flat=True)
            )
            missing_qs = (
                SalesInvoice.objects.filter(
                    company=company,
                    environment=environment,
                    status=SalesInvoice.STATUS_VALIDATED,
                )
                .exclude(id__in=existing_inv_ids)
                .prefetch_related("payments")
                .order_by("issued_at", "created_at")
            )

            for inv in missing_qs:
                bd = compute_invoice_credit_breakdown(inv)
                if not bd["is_credit"]:
                    continue
                notes_count = ElectronicNote.objects.filter(
                    source_invoice=inv, status=ElectronicNote.STATUS_VALIDATED
                ).count()
                pos_ret_count = PosReturn.objects.filter(
                    original_sale__sales_invoice=inv,
                    electronic_note__isnull=True,
                    fiscal_status="accepted",
                ).count()
                entry = {
                    "company_id": str(company.id),
                    "invoice_id": str(inv.id),
                    "fiscal_number": inv.fiscal_number or inv.display_number,
                    "issued_at": inv.issued_at.isoformat() if inv.issued_at else None,
                    "original_invoice_total": str(bd["original_invoice_total"]),
                    "initial_cash_paid": str(bd["initial_cash_paid"]),
                    "credit_amount": str(bd["credit_amount"]),
                    "associated_validated_notes": notes_count,
                    "associated_pos_returns": pos_ret_count,
                }
                if apply_changes and str(inv.id) in explicit_ids:
                    acc = ensure_receivable_for_invoice(inv)
                    if acc:
                        for note in ElectronicNote.objects.filter(
                            source_invoice=inv, status=ElectronicNote.STATUS_VALIDATED
                        ):
                            apply_electronic_note_to_receivable(note)
                        for ret in PosReturn.objects.filter(
                            original_sale__sales_invoice=inv,
                            electronic_note__isnull=True,
                            fiscal_status="accepted",
                        ):
                            apply_pos_return_to_receivable(ret)
                        report["explicit_created"].append({**entry, "account_id": str(acc.id)})
                else:
                    report["historical_review_required"].append(entry)

        self.stdout.write(json.dumps(report, indent=2, ensure_ascii=False))
