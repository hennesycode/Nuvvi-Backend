from django.core.management.base import BaseCommand

from apps.billing.models import CheckoutOrder
from apps.billing.wompi_provisioning import provision_customer_account_for_order


class Command(BaseCommand):
    help = "Reprocesa de forma idempotente órdenes Wompi aprobadas pendientes de activación o correo."

    def add_arguments(self, parser):
        parser.add_argument(
            "--reference",
            type=str,
            default="",
            help="Referencia específica de CheckoutOrder (opcional).",
        )
        parser.add_argument(
            "--retry-invoices",
            action="store_true",
            help="Reintenta enriquecer y emitir facturas en borrador para órdenes aprobadas.",
        )

    def handle(self, *args, **options):
        ref = (options.get("reference") or "").strip()
        retry_invoices = bool(options.get("retry_invoices"))
        qs = CheckoutOrder.objects.filter(status=CheckoutOrder.Status.APPROVED).order_by("created_at")
        if ref:
            qs = qs.filter(reference=ref)

        processed = 0
        recovered = 0
        failed = 0
        for order in qs:
            needs_work = (
                not order.provisioned_user_id
                or not order.provisioned_subscription_id
                or not order.welcome_email_sent_at
            )
            if not needs_work and not retry_invoices and not ref:
                continue
            processed += 1
            try:
                updated = provision_customer_account_for_order(order.id)
                if retry_invoices and updated and updated.provisioned_subscription_id:
                    from apps.invoicing.platform_issuer import create_subscription_invoice_for_order

                    inv = create_subscription_invoice_for_order(updated, auto_emit=True, actor=None)
                    self.stdout.write(
                        f"INVOICE {updated.reference} · id={getattr(inv, 'id', None)} "
                        f"status={getattr(inv, 'status', None)} cufe={bool(getattr(inv, 'cufe', ''))}"
                    )
                if updated and updated.provisioned_subscription_id:
                    recovered += 1
                    self.stdout.write(
                        self.style.SUCCESS(
                            f"OK {updated.reference} · tenant={updated.provisioned_tenant_id} "
                            f"company={updated.provisioned_company_id} "
                            f"sub={updated.provisioned_subscription_id} "
                            f"email_sent={bool(updated.welcome_email_sent_at)}"
                        )
                    )
                else:
                    failed += 1
                    self.stdout.write(self.style.WARNING(f"INCOMPLETA {order.reference}"))
            except Exception as exc:
                failed += 1
                self.stderr.write(self.style.ERROR(f"ERROR {order.reference}: {exc}"))

        self.stdout.write(
            f"Finalizado: {processed} revisadas, {recovered} activadas/recuperadas, {failed} con error."
        )
