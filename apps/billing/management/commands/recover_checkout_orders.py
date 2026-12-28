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
            help="Reintenta enriquecer y emitir facturas en borrador o rechazadas para órdenes aprobadas.",
        )
        parser.add_argument(
            "--document-number",
            type=int,
            default=None,
            help="Consecutivo explícito (POST /invoice) para resolver colisiones de numeración sin tocar documentos previos.",
        )
        parser.add_argument(
            "--sync-client",
            action="store_true",
            help="Resuelve IDs reales de catálogos MATIAS (CC/NIT, persona natural/jurídica, ciudad) y actualiza el cliente en MATIAS.",
        )
        parser.add_argument(
            "--release-archived-email-nit",
            type=str,
            default="",
            help="SOLO SANDBOX: libera explícitamente el correo retenido por una ficha archivada en MATIAS (por su NIT/CC) usando un alias, preservando documento, UUID e historial.",
        )
        parser.add_argument(
            "--archived-email-alias",
            type=str,
            default="",
            help="Correo alias opcional para --release-archived-email-nit (ej. archived-1006858289@nuvvi.cloud).",
        )

    def handle(self, *args, **options):
        ref = (options.get("reference") or "").strip()
        retry_invoices = bool(options.get("retry_invoices"))
        doc_number = options.get("document_number")
        sync_client = bool(options.get("sync_client"))
        release_nit = (options.get("release_archived_email_nit") or "").strip()
        release_alias = (options.get("archived_email_alias") or "").strip()

        if release_nit:
            from django.core.management.base import CommandError
            from apps.companies.services import CompanyApplicationService

            alias = release_alias or f"archived-{release_nit}@nuvvi.cloud"
            try:
                svc = CompanyApplicationService(environment="sandbox", user=None, request=None)
                rel = svc.release_archived_matias_customer_email(nit=release_nit, new_email=alias)
                self.stdout.write(
                    self.style.SUCCESS(
                        f"RELEASE_EMAIL nit={rel['nit']} uuid={rel['client_uuid']} "
                        f"old={rel['old_email']} new={rel['new_email']} "
                        f"verified={rel['verified_email']} "
                        f"freed_in_listing={rel['old_email_freed_in_listing']} "
                        f"ok={rel['ok']}"
                    )
                )
                if not rel["ok"]:
                    self.stderr.write(self.style.WARNING(f"ERROR_DETAIL: {rel.get('error')}"))
            except Exception as exc:
                raise CommandError(f"No se pudo liberar el correo en MATIAS Sandbox: {exc}") from exc
            if not ref:
                return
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
            if not needs_work and not retry_invoices and not sync_client and not ref:
                continue
            processed += 1
            try:
                updated = provision_customer_account_for_order(order.id)
                if sync_client and updated and updated.provisioned_company_id:
                    from apps.billing.wompi_provisioning import (
                        _sync_company_and_quota_with_matias,
                        resolve_company_matias_catalog_fields,
                    )

                    company = updated.provisioned_company
                    billing = updated.billing_data or {}
                    cat = resolve_company_matias_catalog_fields(company.environment, billing)
                    changed_fields: list[str] = []
                    for field in (
                        "identity_document_id",
                        "identity_document_code",
                        "identity_document_name",
                        "organization_type_id",
                        "organization_type_code",
                        "organization_type_name",
                        "accounting_regime_id",
                        "accounting_regime_code",
                        "accounting_regime_name",
                        "fiscal_regime_id",
                        "fiscal_regime_code",
                        "fiscal_regime_name",
                        "country_id",
                        "department_id",
                        "city_id",
                    ):
                        val = cat.get(field) or ""
                        if val and getattr(company, field, "") != val:
                            setattr(company, field, val)
                            changed_fields.append(field)
                    if changed_fields:
                        changed_fields.append("updated_at")
                        company.save(update_fields=changed_fields)
                    if updated.provisioned_subscription:
                        _sync_company_and_quota_with_matias(company, updated.provisioned_subscription, updated)
                    link = company.provider_links.filter(environment=company.environment).first()
                    self.stdout.write(
                        f"CLIENT {updated.reference} · company={company.id} "
                        f"client_uuid={getattr(link, 'matias_client_uuid', '') or 'PENDING'} "
                        f"provider_status={getattr(link, 'provider_status', '')} "
                        f"doc={company.identity_document_code}({company.identity_document_id}) "
                        f"org={company.organization_type_name}({company.organization_type_id}) "
                        f"acc={company.accounting_regime_id} fiscal={company.fiscal_regime_id} "
                        f"city={company.city_id} "
                        f"quota_sync={getattr(updated.provisioned_subscription, 'matias_sync_status', '')}"
                    )
                if retry_invoices and updated and updated.provisioned_subscription_id:
                    from apps.invoicing.platform_issuer import create_subscription_invoice_for_order

                    inv = create_subscription_invoice_for_order(
                        updated,
                        auto_emit=True,
                        actor=None,
                        document_number=doc_number,
                    )
                    inv_number = (
                        getattr(inv, "fiscal_number", "")
                        or f"{getattr(inv, 'prefix', '') or ''}{getattr(inv, 'number', '') or ''}"
                    )
                    self.stdout.write(
                        f"INVOICE {updated.reference} · id={getattr(inv, 'id', None)} "
                        f"status={getattr(inv, 'status', None)} "
                        f"number={inv_number} "
                        f"cufe={bool(getattr(inv, 'cufe', ''))}"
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
