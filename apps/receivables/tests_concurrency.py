from __future__ import annotations

import threading
import unittest
from datetime import timedelta
from decimal import Decimal

from django.db import connection, connections
from django.test import TransactionTestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.companies.models import Company
from apps.invoicing.models import SalesInvoice, SalesInvoicePayment
from apps.receivables.models import CustomerPayment, ReceivableAccount
from apps.receivables.services import (
    ReceivableError,
    ensure_receivable_for_invoice,
    register_payment,
    reverse_payment,
    sync_account_statuses_for_company,
)
from apps.tenants.models import Tenant


@unittest.skipUnless(
    connection.vendor == "mysql",
    "Las pruebas de concurrencia real con select_for_update requieren MySQL 8.4.13 (no SQLite).",
)
class ReceivablesMySQLConcurrencyTests(TransactionTestCase):
    """Pruebas concurrentes multi-hilo reales para MySQL 8.4.13."""

    def setUp(self):
        self.owner = User.objects.create_user(email="conc-owner@nuvvi.local", password="StrongPassword123!")
        self.tenant = Tenant.objects.create(name="Tenant Conc", status=Tenant.Status.ACTIVE)
        self.company = Company.objects.create(
            tenant=self.tenant,
            owner_user=self.owner,
            environment="sandbox",
            legal_name="CONCURRENCIA SAS",
            nit="900111222",
            email="conc@nuvvi.local",
        )
        self.inv = SalesInvoice.objects.create(
            company=self.company,
            environment="sandbox",
            customer_name="Cliente Concurrente",
            customer_dni="12345678",
            status=SalesInvoice.STATUS_VALIDATED,
            payment_terms=SalesInvoice.PAYMENT_CREDIT,
            credit_due_date=timezone.localdate() - timedelta(days=5),
            fiscal_number="FEV-CONC-1",
            total=Decimal("100000.00"),
            issued_at=timezone.now(),
            validated_at=timezone.now(),
            created_by=self.owner,
        )
        SalesInvoicePayment.objects.create(
            invoice=self.inv,
            payment_method_id=SalesInvoicePayment.METHOD_CREDIT,
            means_payment_id=10,
            means_payment_name="Efectivo",
            value_paid=Decimal("100000.00"),
            due_date=self.inv.credit_due_date,
        )

    def test_concurrent_account_creation_creates_only_one_account(self):
        barrier = threading.Barrier(4)
        results: list = []
        errors: list = []

        def worker():
            try:
                barrier.wait()
                acc = ensure_receivable_for_invoice(self.inv, actor=self.owner)
                results.append(acc.id)
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(ReceivableAccount.objects.filter(invoice=self.inv).count(), 1)

    def test_concurrent_payments_never_overpay_or_duplicate_receipts(self):
        acc = ensure_receivable_for_invoice(self.inv, actor=self.owner)
        barrier = threading.Barrier(2)
        outcomes: list[str] = []

        def pay(idem: str):
            try:
                barrier.wait()
                register_payment(
                    company=self.company,
                    account_id=acc.id,
                    amount_raw=Decimal("70000.00"),
                    payment_date_raw=timezone.localdate(),
                    means_payment_id=10,
                    idempotency_key=idem,
                    actor=self.owner,
                )
                outcomes.append("ok")
            except ReceivableError as exc:
                outcomes.append(exc.code)
            finally:
                connections.close_all()

        t1 = threading.Thread(target=pay, args=("conc-pay-1",))
        t2 = threading.Thread(target=pay, args=("conc-pay-2",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        acc.refresh_from_db()
        self.assertEqual(outcomes.count("ok"), 1)
        self.assertEqual(outcomes.count("overpayment_not_allowed"), 1)
        self.assertEqual(acc.balance_due, Decimal("30000.00"))
        self.assertEqual(CustomerPayment.objects.filter(company=self.company).count(), 1)

    def test_concurrent_payment_vs_reversal_and_status_sync_keep_consistent_balance(self):
        acc = ensure_receivable_for_invoice(self.inv, actor=self.owner)
        p1, _, _ = register_payment(
            company=self.company,
            account_id=acc.id,
            amount_raw=Decimal("60000.00"),
            payment_date_raw=timezone.localdate(),
            means_payment_id=10,
            idempotency_key="base-60k",
            actor=self.owner,
        )
        barrier = threading.Barrier(3)
        errors: list = []

        def do_pay():
            try:
                barrier.wait()
                register_payment(
                    company=self.company,
                    account_id=acc.id,
                    amount_raw=Decimal("40000.00"),
                    payment_date_raw=timezone.localdate(),
                    means_payment_id=47,
                    idempotency_key="race-40k",
                    actor=self.owner,
                )
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        def do_reverse():
            try:
                barrier.wait()
                reverse_payment(company=self.company, payment_id=p1.id, reason="Reverso concurrente QA", actor=self.owner)
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        def do_sync():
            try:
                barrier.wait()
                sync_account_statuses_for_company(self.company)
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=fn) for fn in (do_pay, do_reverse, do_sync)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        acc.refresh_from_db()
        # p1 (60k) reversado + pago 40k aplicado -> saldo exacto 60k, nunca negativo
        self.assertEqual(acc.balance_due, Decimal("60000.00"))
        self.assertEqual(acc.status, ReceivableAccount.STATUS_OVERDUE)
        receipts = list(CustomerPayment.objects.filter(company=self.company).values_list("receipt_number", flat=True))
        self.assertEqual(len(receipts), len(set(receipts)))

    def test_concurrent_reconciliation_sync_issues_is_idempotent(self):
        from apps.receivables.models import ReceivableSyncIssue
        from apps.receivables.services import record_receivable_sync_issue, retry_pending_sync_issues

        record_receivable_sync_issue(
            company=self.company,
            event_type=ReceivableSyncIssue.EVENT_INVOICE_CREATED,
            source_key=f"invoice:{self.inv.id}",
            source_id=str(self.inv.id),
            source_number=self.inv.fiscal_number,
            error="Fallo simulado",
        )
        barrier = threading.Barrier(3)
        errors: list = []

        def run_retry():
            try:
                barrier.wait()
                retry_pending_sync_issues(company=self.company, environment="sandbox", actor=self.owner)
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=run_retry) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(ReceivableAccount.objects.filter(invoice=self.inv).count(), 1)
        self.assertEqual(
            ReceivableSyncIssue.objects.filter(company=self.company, status=ReceivableSyncIssue.STATUS_PENDING).count(),
            0,
        )
