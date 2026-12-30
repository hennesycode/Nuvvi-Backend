"""Emisión de facturas: reservas, intento persistido, MATIAS y confirmación fiscal."""
from __future__ import annotations

import re
import uuid
from decimal import Decimal
from urllib.parse import urlencode

from django.db import transaction
from django.db.models import Max, Sum
from django.utils import timezone

from apps.billing.models import SubscriptionModuleBalance
from apps.companies.models import CompanyProviderLink
from apps.dian.matias_service import decrypt_secret, get_connection, is_token_expired, matias_request
from apps.inventory import stock_services
from apps.inventory.models import StockBalance, StockMovement
from apps.invoicing.models import (
    InvoiceEmissionAttempt,
    InvoiceFiscalPreparation,
    SalesInvoice,
    StockReservation,
)
from .fiscal import FiscalError


class EmissionError(FiscalError):
    pass


def emission_enabled_for(company) -> bool:
    """Habilitación fiscal explícita por ambiente; producción es fail-closed."""
    from django.conf import settings

    if company.environment == "production":
        return bool(
            getattr(settings, "MATIAS_INVOICE_EMISSION_ENABLED", False)
            and getattr(settings, "MATIAS_PRODUCTION_EMISSION_ENABLED", False)
        )
    return bool(
        getattr(settings, "MATIAS_INVOICE_EMISSION_ENABLED", False)
        or getattr(settings, "MATIAS_SANDBOX_EMISSION_ENABLED", False)
    )


def _connection(company):
    connection = get_connection(company.environment)
    if not connection.enabled or not connection.base_url or not connection.encrypted_access_token or is_token_expired(connection):
        raise EmissionError("La conexión MATIAS no está activa o el token venció.", code="matias_not_configured")
    if getattr(company, "is_platform_issuer", False):
        # La cuenta principal de Casa de Software factura sin client_uuid
        return connection, None
    link = CompanyProviderLink.objects.filter(
        company=company,
        provider=CompanyProviderLink.PROVIDER_MATIAS,
        environment=company.environment,
    ).exclude(matias_client_uuid="").first()
    if not link:
        raise EmissionError("La empresa no tiene vínculo MATIAS con client_uuid.", code="matias_link_missing")
    return connection, link


def _active_balance(company):
    now = timezone.now()
    balance = (
        SubscriptionModuleBalance.objects.select_for_update()
        .filter(
            company=company,
            tenant_id=company.tenant_id,
            module=SubscriptionModuleBalance.Module.INVOICING,
            status=SubscriptionModuleBalance.Status.ACTIVE,
            period_starts_at__lte=now,
            period_ends_at__gt=now,
        )
        .order_by("period_ends_at")
        .first()
    )
    if balance or not company.tenant_id:
        return balance
    from apps.subscriptions.matias_quota_service import ensure_invoicing_module_balance
    from apps.subscriptions.models import Subscription

    active_sub = (
        Subscription.objects.filter(
            tenant_id=company.tenant_id,
            status__in=(Subscription.Status.ACTIVE, Subscription.Status.TRIALING),
            current_period_start__lte=now,
            current_period_end__gt=now,
        )
        .order_by("-current_period_end", "-id")
        .first()
    )
    if active_sub:
        ensure_invoicing_module_balance(active_sub, company=company)
        balance = (
            SubscriptionModuleBalance.objects.select_for_update()
            .filter(
                company=company,
                tenant_id=company.tenant_id,
                module=SubscriptionModuleBalance.Module.INVOICING,
                status=SubscriptionModuleBalance.Status.ACTIVE,
                period_starts_at__lte=now,
                period_ends_at__gt=now,
            )
            .order_by("period_ends_at")
            .first()
        )
    return balance


def reserve_resources(invoice):
    """Reserva stock y cupo antes de transmitir. Idempotente por factura."""
    with transaction.atomic():
        invoice = SalesInvoice.objects.select_for_update().get(pk=invoice.pk)
        if invoice.status == SalesInvoice.STATUS_VALIDATED:
            raise EmissionError("La factura ya está validada.", code="invoice_final")
        skip_inventory = bool((invoice.customer_snapshot or {}).get("skip_inventory_deduction")) or getattr(invoice.company, "is_platform_issuer", False)
        if getattr(invoice.company, "is_platform_issuer", False):
            invoice.inventory_state = "skipped"
        if invoice.inventory_state != "confirmed" and invoice.inventory_state != "reserved" and not skip_inventory:
            if not invoice.location_id:
                raise EmissionError("La factura no tiene ubicación de salida.", code="location_required")
            quantities: dict[int, Decimal] = {}
            for line in invoice.lines.all():
                if not line.variant_id:
                    raise EmissionError("Una línea no tiene variante válida.", code="variant_missing")
                quantities[line.variant_id] = quantities.get(line.variant_id, Decimal("0")) + line.quantity
            for variant_id, quantity in sorted(quantities.items()):
                balance = (
                    StockBalance.objects.select_for_update()
                    .filter(company=invoice.company, variant_id=variant_id, location_id=invoice.location_id)
                    .first()
                )
                if not balance:
                    raise EmissionError("No hay existencias para una de las variantes.", code="stock_missing")
                reserved_others = (
                    StockReservation.objects.filter(
                        company=invoice.company,
                        variant_id=variant_id,
                        location_id=invoice.location_id,
                        status=StockReservation.STATUS_ACTIVE,
                    )
                    .exclude(invoice=invoice)
                    .aggregate(total=Sum("quantity"))["total"]
                    or Decimal("0")
                )
                available = balance.quantity - reserved_others
                if quantity > available:
                    raise EmissionError(
                        f"Stock insuficiente para la variante {variant_id}: disponible {available}.",
                        code="stock_insufficient",
                    )
                StockReservation.objects.update_or_create(
                    invoice=invoice,
                    variant_id=variant_id,
                    location_id=invoice.location_id,
                    defaults={
                        "company": invoice.company,
                        "quantity": quantity,
                        "status": StockReservation.STATUS_ACTIVE,
                        "emission_ref": invoice.document_uuid,
                    },
                )
            invoice.inventory_state = "reserved"
        if invoice.quota_state not in ("reserved", "consumed", "platform_unlimited"):
            if getattr(invoice.company, "is_platform_issuer", False):
                invoice.quota_state = "platform_unlimited"
            else:
                balance = _active_balance(invoice.company)
                if not balance:
                    raise EmissionError("No hay cupo de facturación vigente.", code="quota_missing")
                if balance.remaining_documents - balance.committed_documents < 1:
                    raise EmissionError("El cupo de documentos está agotado.", code="quota_exhausted")
                balance.committed_documents += 1
                balance.save(update_fields=["committed_documents", "updated_at"])
                invoice.quota_balance = balance
                invoice.quota_state = "reserved"
        invoice.save(update_fields=["inventory_state", "quota_state", "quota_balance", "updated_at"])
        return invoice


def release_resources(invoice):
    with transaction.atomic():
        invoice = SalesInvoice.objects.select_for_update().get(pk=invoice.pk)
        if invoice.inventory_state == "confirmed":
            return
        invoice.stock_reservations.filter(status=StockReservation.STATUS_ACTIVE).update(
            status=StockReservation.STATUS_RELEASED, released_at=timezone.now()
        )
        if invoice.quota_state == "reserved" and invoice.quota_balance_id:
            balance = SubscriptionModuleBalance.objects.select_for_update().get(pk=invoice.quota_balance_id)
            balance.committed_documents = max(balance.committed_documents - 1, 0)
            balance.save(update_fields=["committed_documents", "updated_at"])
        if invoice.inventory_state == "reserved":
            invoice.inventory_state = "released"
        if invoice.quota_state == "reserved":
            invoice.quota_state = "released"
        invoice.save(update_fields=["inventory_state", "quota_state", "updated_at"])


def _consume_quota(invoice):
    with transaction.atomic():
        invoice = SalesInvoice.objects.select_for_update().get(pk=invoice.pk)
        if invoice.quota_state == "consumed" or not invoice.quota_balance_id:
            return
        balance = SubscriptionModuleBalance.objects.select_for_update().get(pk=invoice.quota_balance_id)
        if invoice.quota_state == "reserved":
            balance.committed_documents = max(balance.committed_documents - 1, 0)
        if balance.consumed_documents + 1 > balance.quota:
            raise EmissionError("El consumo excedería el cupo contratado.", code="quota_exhausted")
        balance.consumed_documents += 1
        balance.save(update_fields=["committed_documents", "consumed_documents", "updated_at"])
        SalesInvoice.objects.filter(pk=invoice.pk).update(quota_state="consumed", updated_at=timezone.now())
        try:
            from apps.subscriptions.matias_quota_service import sync_subscription_counters_from_balance

            sync_subscription_counters_from_balance(invoice.company)
        except Exception:
            pass


def confirm_inventory(invoice, actor=None):
    """Confirma la salida una sola vez. Si falla, la factura sigue validada con inventario pendiente."""
    invoice = SalesInvoice.objects.select_related("company").get(pk=invoice.pk)
    if (
        invoice.inventory_state in ("confirmed", "skipped")
        or getattr(invoice.company, "is_platform_issuer", False)
        or (invoice.customer_snapshot or {}).get("skip_inventory_deduction")
    ):
        return invoice
    key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"invoice-stock:{invoice.id}"))
    existing = StockMovement.objects.filter(company=invoice.company, idempotency_key=key).first()
    if existing and existing.status == StockMovement.CONFIRMED:
        SalesInvoice.objects.filter(pk=invoice.pk).update(
            inventory_state="confirmed", inventory_movement=existing, updated_at=timezone.now()
        )
        return SalesInvoice.objects.get(pk=invoice.pk)
    with transaction.atomic():
        locked = SalesInvoice.objects.select_for_update().get(pk=invoice.pk)
        locked.stock_reservations.filter(status=StockReservation.STATUS_ACTIVE).update(
            status=StockReservation.STATUS_CONSUMED, consumed_at=timezone.now()
        )
        movement = stock_services.create_draft(
            company=invoice.company,
            actor=actor or invoice.created_by,
            data={
                "movement_type": StockMovement.OUT,
                "reason": "Factura electrónica",
                "reference": invoice.fiscal_number or str(invoice.id),
                "observations": f"Salida por factura {invoice.id}",
                "idempotency_key": key,
                "lines": [
                    {"variant": line.variant_id, "location": invoice.location_id, "quantity": line.quantity}
                    for line in invoice.lines.all()
                ],
            },
        )
        if movement.status == StockMovement.DRAFT:
            stock_services.confirm(
                company=invoice.company,
                tenant=invoice.company.tenant,
                movement_id=movement.pk,
                actor=actor or invoice.created_by,
                audit=lambda _movement: None,
            )
        locked.inventory_state = "confirmed"
        locked.inventory_movement = movement
        locked.last_error = ""
        locked.save(update_fields=["inventory_state", "inventory_movement", "last_error", "updated_at"])
    return SalesInvoice.objects.get(pk=invoice.pk)


def _extract_fiscal_number(data):
    for container in (data, data.get("data") if isinstance(data.get("data"), dict) else {}):
        for key in ("document_number", "number", "fiscal_number"):
            if isinstance(container, dict) and container.get(key):
                return str(container[key])
    message = str((data.get("response") or {}).get("StatusMessage") or "")
    match = re.search(r"\b([A-Z]{2,6}\d{1,12}|\d{1,20})\b", message.replace(",", " "))
    return match.group(1) if match else ""


def _response_classification(response):
    from apps.dian.fiscal_engine import classify_matias_response

    classification, code, extracted = classify_matias_response(response)
    return classification, code, extracted["primary"], extracted


def _apply_accepted(invoice, attempt, data, actor=None):
    fiscal = data.get("response") or {}
    qr = data.get("qr") if isinstance(data.get("qr"), dict) else {}
    cufe = str(data.get("XmlDocumentKey") or fiscal.get("XmlDocumentKey") or "")
    number = _extract_fiscal_number(data)
    with transaction.atomic():
        locked = SalesInvoice.objects.select_for_update().get(pk=invoice.pk)
        locked.status = SalesInvoice.STATUS_VALIDATED
        locked.fiscal_number = number or locked.fiscal_number
        if number:
            locked.prefix = ""
            locked.number = number[:40]
        locked.cufe = cufe or locked.cufe
        locked.validated_at = timezone.now()
        if not locked.issued_at:
            locked.issued_at = locked.validated_at
        locked.rejection_reason = ""
        locked.last_error = ""
        locked.save(update_fields=["status", "fiscal_number", "prefix", "number", "cufe", "validated_at", "issued_at", "rejection_reason", "last_error", "updated_at"])
    InvoiceEmissionAttempt.objects.filter(pk=attempt.pk).update(
        status=InvoiceEmissionAttempt.STATUS_VALIDATED,
        is_valid=True,
        dian_status_code=str(fiscal.get("StatusCode") or ""),
        fiscal_number=number,
        message=str(fiscal.get("StatusMessage") or ""),
        response_summary={
            "StatusCode": fiscal.get("StatusCode"),
            "StatusMessage": fiscal.get("StatusMessage"),
            "IsValid": fiscal.get("IsValid"),
            "XmlDocumentKey": cufe,
            "qr_dian": str(qr.get("qrDian") or ""),
            "qr_data": str(qr.get("data") or ""),
        },
        updated_at=timezone.now(),
    )
    try:
        confirm_inventory(invoice, actor=actor)
    except Exception as exc:
        SalesInvoice.objects.filter(pk=invoice.pk).update(
            inventory_state="pending", last_error=f"Inventario pendiente: {exc}", updated_at=timezone.now()
        )
    try:
        _consume_quota(SalesInvoice.objects.get(pk=invoice.pk))
    except Exception as exc:
        SalesInvoice.objects.filter(pk=invoice.pk).update(
            last_error=f"Cupo pendiente: {exc}", updated_at=timezone.now()
        )
    final_invoice = SalesInvoice.objects.get(pk=invoice.pk)
    try:
        from apps.api_keys.webhook_service import dispatch_webhook_event

        dispatch_webhook_event(
            final_invoice.company,
            "invoice.validated",
            {
                "invoice_id": str(final_invoice.pk),
                "fiscal_number": final_invoice.fiscal_number or final_invoice.display_number,
                "cufe": final_invoice.cufe,
                "total": str(final_invoice.total),
                "customer_name": final_invoice.customer_name,
            },
        )
    except Exception:
        pass
    try:
        from .documents import schedule_document_recovery

        schedule_document_recovery(final_invoice, attempt=attempt)
    except Exception:
        # La recuperación documental nunca altera el estado fiscal.
        pass
    try:
        from apps.receivables.services import ensure_receivable_for_invoice

        ensure_receivable_for_invoice(final_invoice, actor=actor)
    except Exception as exc:
        # La aceptación fiscal nunca se revierte, pero el fallo queda registrado y recuperable.
        from apps.receivables.models import ReceivableSyncIssue
        from apps.receivables.services import record_receivable_sync_issue

        record_receivable_sync_issue(
            company=final_invoice.company,
            event_type=ReceivableSyncIssue.EVENT_INVOICE_CREATED,
            source_key=f"invoice:{final_invoice.id}",
            source_id=str(final_invoice.id),
            source_number=final_invoice.fiscal_number or final_invoice.display_number,
            error=exc,
        )
    return final_invoice


def _simulated_response(attempt):
    if attempt.simulation_scenario == "rejected":
        return {
            "ok": True,
            "status_code": 200,
            "error_type": None,
            "data": {
                "response": {
                    "IsValid": "false",
                    "StatusCode": "99",
                    "StatusMessage": "Documento SIMULADO rechazado: revisa los datos fiscales.",
                }
            },
        }
    if attempt.simulation_scenario == "uncertain":
        return {"ok": True, "status_code": 200, "error_type": None, "data": {"success": True, "message": "Simulación: resultado incierto."}}
    number = f"SIM-{str(attempt.pk)[:8].upper()}"
    return {
        "ok": True,
        "status_code": 200,
        "error_type": None,
        "data": {
            "uuid": f"sim-{attempt.pk}",
            "XmlDocumentKey": f"SIM-CUFE-{str(attempt.pk)[:8].upper()}",
            "document_number": number,
            "response": {
                "IsValid": "true",
                "StatusCode": "00",
                "StatusMessage": f"Documento SIMULADO {number}, aceptado localmente. No es una validación DIAN real.",
            },
        },
    }


def process_attempt(attempt_id, actor=None):
    attempt = InvoiceEmissionAttempt.objects.select_related("invoice", "company", "preparation").get(pk=attempt_id)
    invoice = attempt.invoice
    if attempt.status in (InvoiceEmissionAttempt.STATUS_VALIDATED, InvoiceEmissionAttempt.STATUS_REJECTED):
        return attempt
    if invoice.status == SalesInvoice.STATUS_VALIDATED:
        InvoiceEmissionAttempt.objects.filter(
            pk=attempt.pk, status=InvoiceEmissionAttempt.STATUS_QUEUED
        ).update(
            status=InvoiceEmissionAttempt.STATUS_FAILED,
            message="La factura ya estaba validada por otro intento; no se reenvía.",
            updated_at=timezone.now(),
        )
        return InvoiceEmissionAttempt.objects.get(pk=attempt.pk)
    claimed = InvoiceEmissionAttempt.objects.filter(
        pk=attempt.pk, status=InvoiceEmissionAttempt.STATUS_QUEUED
    ).update(status=InvoiceEmissionAttempt.STATUS_SENDING, updated_at=timezone.now())
    if not claimed:
        return InvoiceEmissionAttempt.objects.get(pk=attempt.pk)
    attempt.refresh_from_db()
    invoice.refresh_from_db()
    if invoice.status in (
        SalesInvoice.STATUS_VALIDATED,
        SalesInvoice.STATUS_REJECTED,
        SalesInvoice.STATUS_UNCERTAIN,
    ):
        # Otro intento ya resolvió (o dejó incierta) la factura: no reenviar el documento.
        InvoiceEmissionAttempt.objects.filter(pk=attempt.pk).update(
            status=InvoiceEmissionAttempt.STATUS_FAILED,
            message="Operación duplicada: la factura ya fue resuelta o quedó incierta por otro intento.",
            updated_at=timezone.now(),
        )
        return InvoiceEmissionAttempt.objects.get(pk=attempt.pk)
    from .platform_issuer import subscription_blocks_electronic_invoice

    blocked_by_sub, blocked_sub_id = subscription_blocks_electronic_invoice(invoice)
    if blocked_by_sub:
        msg = f"Emisión bloqueada: la suscripción #{blocked_sub_id} está configurada sin facturación electrónica."
        InvoiceEmissionAttempt.objects.filter(pk=attempt.pk).update(
            status=InvoiceEmissionAttempt.STATUS_FAILED,
            message=msg,
            updated_at=timezone.now(),
        )
        SalesInvoice.objects.filter(pk=invoice.pk).update(
            status=SalesInvoice.STATUS_DRAFT,
            last_error=msg,
            updated_at=timezone.now(),
        )
        release_resources(invoice)
        return InvoiceEmissionAttempt.objects.get(pk=attempt.pk)
    preparation = attempt.preparation
    with transaction.atomic():
        locked_inv = SalesInvoice.objects.select_for_update().get(pk=invoice.pk)
        if locked_inv.status == SalesInvoice.STATUS_VALIDATED:
            InvoiceEmissionAttempt.objects.filter(pk=attempt.pk).update(
                status=InvoiceEmissionAttempt.STATUS_FAILED,
                message="La factura ya fue validada por otro intento; no se reenvía.",
                updated_at=timezone.now(),
            )
            return InvoiceEmissionAttempt.objects.get(pk=attempt.pk)
        locked_prep = (
            InvoiceFiscalPreparation.objects.select_for_update().filter(pk=attempt.preparation_id).first()
            if attempt.preparation_id
            else None
        )
        if (
            not locked_prep
            or locked_prep.status != InvoiceFiscalPreparation.STATUS_PREPARED
            or locked_prep.invoice_version != locked_inv.version
        ):
            InvoiceEmissionAttempt.objects.filter(pk=attempt.pk).update(
                status=InvoiceEmissionAttempt.STATUS_FAILED,
                message="La preparación fiscal no corresponde a la versión vigente.",
                updated_at=timezone.now(),
            )
            has_other_active = locked_inv.emission_attempts.exclude(pk=attempt.pk).filter(
                status__in=(InvoiceEmissionAttempt.STATUS_QUEUED, InvoiceEmissionAttempt.STATUS_SENDING, InvoiceEmissionAttempt.STATUS_VALIDATED)
            ).exists()
            if not has_other_active:
                release_resources(locked_inv)
            return InvoiceEmissionAttempt.objects.get(pk=attempt.pk)
        preparation = locked_prep
    if attempt.simulated:
        response = _simulated_response(attempt)
    else:
        from django.conf import settings

        if not emission_enabled_for(attempt.company):
            InvoiceEmissionAttempt.objects.filter(pk=attempt.pk).update(
                status=InvoiceEmissionAttempt.STATUS_FAILED,
                message="Emisión real bloqueada: el gate fiscal/UBL no está verificado.",
                updated_at=timezone.now(),
            )
            SalesInvoice.objects.filter(pk=invoice.pk).update(
                status=SalesInvoice.STATUS_PREPARED,
                last_error="Emisión real bloqueada por el gate fiscal/UBL.",
                updated_at=timezone.now(),
            )
            release_resources(invoice)
            return InvoiceEmissionAttempt.objects.get(pk=attempt.pk)
        try:
            connection, link = _connection(attempt.company)
            token = decrypt_secret(connection.encrypted_access_token)
        except Exception:
            InvoiceEmissionAttempt.objects.filter(pk=attempt.pk).update(
                status=InvoiceEmissionAttempt.STATUS_FAILED,
                message="No se pudo preparar la conexión MATIAS (configuración o token).",
                updated_at=timezone.now(),
            )
            SalesInvoice.objects.filter(pk=invoice.pk).update(
                status=SalesInvoice.STATUS_PREPARED,
                last_error="No se pudo preparar la conexión MATIAS.",
                updated_at=timezone.now(),
            )
            release_resources(invoice)
            return InvoiceEmissionAttempt.objects.get(pk=attempt.pk)
        query = urlencode({"client_uuid": link.matias_client_uuid}) if link and link.matias_client_uuid else ""
        explicit_doc_number = preparation.payload.get("document_number")
        if explicit_doc_number:
            # Consecutivo explícito verificado (ej. recuperación ante colisión FEV1/FEV2):
            # usa POST /invoice según documentación MATIAS, sin tocar documentos previos.
            base_endpoint = "/invoice"
            endpoint = f"{base_endpoint}?{query}" if query else base_endpoint
            method = "POST"
        else:
            prior_rejected_uuid = (
                invoice.emission_attempts.filter(
                    status=InvoiceEmissionAttempt.STATUS_REJECTED,
                    document_uuid=invoice.document_uuid,
                )
                .exclude(matias_uuid="")
                .order_by("-attempt_number")
                .values_list("matias_uuid", flat=True)
                .first()
                or ""
            )
            is_patch_retry = bool(prior_rejected_uuid)
            base_endpoint = f"/auto-increment/invoices/{prior_rejected_uuid}" if is_patch_retry else "/auto-increment/invoices"
            endpoint = f"{base_endpoint}?{query}" if query else base_endpoint
            method = "PATCH" if is_patch_retry else "POST"
        SalesInvoice.objects.filter(pk=invoice.pk).update(status=SalesInvoice.STATUS_SENDING, sent_at=timezone.now(), updated_at=timezone.now())
        try:
            response = matias_request(
                connection,
                endpoint,
                method=method,
                token=token,
                payload=preparation.payload,
                timeout=25,
            )
        except Exception:
            # Un fallo de comunicación tras iniciar el envío es incierto: no se reenvía.
            response = {
                "ok": False,
                "status_code": 0,
                "error_type": "EXCEPTION",
                "data": {},
                "error": "Fallo de comunicación con el proveedor.",
            }
    classification, code, data, extracted = _response_classification(response)
    fiscal = extracted["fiscal"] or {}
    remote_uuid = extracted["shipping_history_uuid"] or str(data.get("uuid") or "")
    zip_key = extracted["zip_key"]
    InvoiceEmissionAttempt.objects.filter(pk=attempt.pk).update(
        http_status=response.get("status_code"),
        provider_code=code,
        matias_uuid=remote_uuid,
        dian_status_code=str(fiscal.get("StatusCode") or ""),
        message=str(data.get("message") or fiscal.get("StatusMessage") or response.get("error") or "")[:2000],
        response_summary={
            "success": data.get("success"),
            "StatusCode": fiscal.get("StatusCode"),
            "StatusMessage": fiscal.get("StatusMessage"),
            "IsValid": fiscal.get("IsValid"),
            "uuid": remote_uuid,
            "zip_key": zip_key,
            "warning_codes": extracted["warning_codes"],
        },
        updated_at=timezone.now(),
    )
    if classification == "zip_pending" and zip_key:
        SalesInvoice.objects.filter(pk=invoice.pk).update(
            status=SalesInvoice.STATUS_UNCERTAIN,
            last_error="Enviada al set de pruebas DIAN (ZipKey pendiente de verificación).",
            updated_at=timezone.now(),
        )
        InvoiceEmissionAttempt.objects.filter(pk=attempt.pk).update(
            status=InvoiceEmissionAttempt.STATUS_UNCERTAIN, updated_at=timezone.now()
        )
        return reconcile_attempt(attempt.pk, actor=actor)
    if classification == "accepted":
        _apply_accepted(invoice, attempt, data, actor=actor)
        if not attempt.simulated:
            from .contingency_monitor import FiscalHealthMonitor
            from .contingency_queue import ContingencyEngine
            from .models import FiscalServiceState

            FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_DIAN, invoice.company.environment)
            FiscalHealthMonitor.record_success(FiscalServiceState.SERVICE_MATIAS, invoice.company.environment)
            ContingencyEngine.mark_regularized_for_document(invoice=invoice)
    elif classification == "rejected":
        SalesInvoice.objects.filter(pk=invoice.pk).update(
            status=SalesInvoice.STATUS_REJECTED,
            rejection_reason=str(fiscal.get("StatusMessage") or data.get("message") or "Rechazo fiscal.")[:2000],
            updated_at=timezone.now(),
        )
        release_resources(invoice)
        InvoiceEmissionAttempt.objects.filter(pk=attempt.pk).update(
            status=InvoiceEmissionAttempt.STATUS_REJECTED, is_valid=False, updated_at=timezone.now()
        )
        try:
            from apps.api_keys.webhook_service import dispatch_webhook_event

            dispatch_webhook_event(
                invoice.company,
                "invoice.rejected",
                {
                    "invoice_id": str(invoice.pk),
                    "reason": str(data.get("message") or "")[:300],
                },
            )
        except Exception:
            pass
    else:
        err_msg = str(data.get("message") or response.get("error") or "Resultado fiscal incierto.")[:2000]
        SalesInvoice.objects.filter(pk=invoice.pk).update(
            status=SalesInvoice.STATUS_UNCERTAIN,
            last_error=err_msg,
            updated_at=timezone.now(),
        )
        InvoiceEmissionAttempt.objects.filter(pk=attempt.pk).update(
            status=InvoiceEmissionAttempt.STATUS_UNCERTAIN, updated_at=timezone.now()
        )
        if not attempt.simulated:
            from .contingency_classifier import FiscalErrorClassifier
            from .contingency_queue import ContingencyEngine
            from .models import ContingencyQueueItem

            err_type = str(response.get("error_type") or "")
            http_st = response.get("status_code") or None
            err_cls = FiscalErrorClassifier.classify(
                http_status=http_st if isinstance(http_st, int) and http_st > 0 else None,
                provider_code=code,
                message=err_msg,
                is_timeout="TIMEOUT" in err_type.upper() or "timeout" in err_msg.lower(),
                is_network_error=err_type in ("EXCEPTION", "NETWORK_ERROR") or http_st == 0,
                payload=data,
            )
            ContingencyEngine.enqueue_from_failure(
                company=invoice.company,
                environment=invoice.company.environment,
                document_kind=ContingencyQueueItem.KIND_INVOICE,
                invoice=invoice,
                attempt_id=str(attempt.pk),
                idempotency_key=str(attempt.document_uuid),
                classification=err_cls,
                raw_error=err_msg,
                actor=actor,
            )
    return InvoiceEmissionAttempt.objects.get(pk=attempt.pk)


def start_emission(invoice, preparation, *, actor=None, simulate=False, simulation_scenario="success"):
    if simulate:
        from django.conf import settings

        if not getattr(settings, "INVOICE_EMISSION_SIMULATOR_ENABLED", False) or invoice.company.environment != "sandbox":
            raise EmissionError("La simulación local no está habilitada.", code="simulation_disabled")
        if simulation_scenario not in ("success", "rejected", "uncertain"):
            raise EmissionError("Escenario de simulación inválido.", code="simulation_invalid")
    if not simulate and invoice.company.environment == "production":
        from apps.companies.dian_onboarding import evaluate_company_readiness

        readiness = evaluate_company_readiness(invoice.company)
        if not readiness["production_ready"]:
            raise EmissionError(
                "La empresa aún no está habilitada para emitir en producción: "
                + (" ".join(readiness["missing_requirements"][:2]) or "Completa la habilitación DIAN."),
                code="production_not_authorized",
                status_code=403,
            )
    with transaction.atomic():
        # Serializa la verificación de estado/preparación y la creación del intento sobre la factura
        # para que dos solicitudes simultáneas (ej. webhook + polling) reutilicen el mismo intento
        # sin invalidar la preparación vigente ni duplicar transmisiones fiscales.
        locked = SalesInvoice.objects.select_for_update().get(pk=invoice.pk)
        active = (
            locked.emission_attempts.filter(
                status__in=[InvoiceEmissionAttempt.STATUS_QUEUED, InvoiceEmissionAttempt.STATUS_SENDING]
            )
            .order_by("-attempt_number")
            .first()
        )
        if active:
            return active
        if locked.status not in (SalesInvoice.STATUS_DRAFT, SalesInvoice.STATUS_PREPARED, SalesInvoice.STATUS_REJECTED):
            raise EmissionError("La factura no está en un estado emisible.", code="invalid_state")
        locked_prep = InvoiceFiscalPreparation.objects.select_for_update().get(pk=preparation.pk)
        if locked_prep.status != InvoiceFiscalPreparation.STATUS_PREPARED or locked_prep.invoice_version != locked.version:
            raise EmissionError("La preparación fiscal está desactualizada.", code="stale_preparation")
        if not locked_prep.payload:
            raise EmissionError("El payload fiscal está vacío.", code="invalid_payload")
        if locked_prep.payload.get("document_number"):
            try:
                explicit_num = int(locked_prep.payload["document_number"])
            except (TypeError, ValueError):
                raise EmissionError("El consecutivo explícito no es un entero válido.", code="invalid_payload")
            if explicit_num <= 0:
                raise EmissionError("El consecutivo explícito debe ser mayor que cero.", code="invalid_payload")
            from .fiscal import has_local_invoice_number_collision

            if has_local_invoice_number_collision(
                locked.company,
                environment=locked.company.environment,
                prefix=locked_prep.prefix,
                document_number=explicit_num,
                resolution_number=locked_prep.resolution_number,
                exclude_invoice_id=locked.pk,
            ):
                raise EmissionError(
                    f"El consecutivo {locked_prep.prefix}{explicit_num} ya está usado por otra factura local.",
                    code="duplicate_document_number",
                    status_code=409,
                )
        reserve_resources(locked)
        last = locked.emission_attempts.aggregate(value=Max("attempt_number"))["value"] or 0
        attempt = InvoiceEmissionAttempt.objects.create(
            invoice=locked,
            company=locked.company,
            environment=locked.company.environment,
            preparation=locked_prep,
            document_uuid=locked_prep.document_uuid,
            attempt_number=last + 1,
            simulated=simulate,
            simulation_scenario=simulation_scenario if simulate else "",
            created_by=actor,
        )
        SalesInvoice.objects.filter(pk=locked.pk).update(
            status=SalesInvoice.STATUS_PREPARED, updated_at=timezone.now()
        )
    return attempt


def reconcile_attempt(attempt_id, actor=None):
    from apps.dian.fiscal_engine import query_matias_status

    attempt = InvoiceEmissionAttempt.objects.select_related("invoice", "company").get(pk=attempt_id)
    invoice = attempt.invoice
    if invoice.status == SalesInvoice.STATUS_VALIDATED:
        return attempt
    if attempt.simulated:
        # La simulación está aislada del proveedor real: no se consulta MATIAS.
        return attempt
    connection, link = _connection(attempt.company)
    token = decrypt_secret(connection.encrypted_access_token)
    zip_key = str((attempt.response_summary or {}).get("zip_key") or "")
    track_id = invoice.cufe if attempt.dian_status_code == "98" and invoice.cufe else ""
    lookup = attempt.matias_uuid or str(attempt.document_uuid)
    q_res = query_matias_status(
        connection,
        token=token,
        client_uuid=link.matias_client_uuid if link else "",
        lookup_uuid=lookup,
        track_id=track_id,
        zip_key=zip_key,
    )
    classification = q_res["classification"]
    extracted = q_res["extracted"]
    data = extracted["primary"]
    if classification == "accepted":
        _apply_accepted(invoice, attempt, data, actor=actor)
        InvoiceEmissionAttempt.objects.filter(pk=attempt.pk).update(
            status=InvoiceEmissionAttempt.STATUS_VALIDATED,
            matias_uuid=extracted["shipping_history_uuid"] or attempt.matias_uuid,
            updated_at=timezone.now(),
        )
    elif classification == "rejected":
        release_resources(invoice)
        SalesInvoice.objects.filter(pk=invoice.pk).update(status=SalesInvoice.STATUS_REJECTED, updated_at=timezone.now())
        InvoiceEmissionAttempt.objects.filter(pk=attempt.pk).update(
            status=InvoiceEmissionAttempt.STATUS_REJECTED,
            matias_uuid=extracted["shipping_history_uuid"] or attempt.matias_uuid,
            updated_at=timezone.now(),
        )
    return InvoiceEmissionAttempt.objects.get(pk=attempt.pk)


def _response_confirms_not_found(response: dict | None, *, used_uuid_lookup: bool = True) -> bool:
    """Devuelve True solo cuando MATIAS confirma explícitamente que el documento no existe.

    Según la documentación oficial de MATIAS (GET /documents/{uuid}):
    un UUID inexistente responde HTTP 200 con {"dataRecord": null, "success": true}.
    Cualquier otra respuesta HTTP 200 ambigua permanece fail-closed (False).
    """
    if not isinstance(response, dict):
        return False
    status_code = response.get("status_code")
    if status_code == 404:
        return True
    if status_code in (0, None) or (isinstance(status_code, int) and (status_code >= 500 or status_code in (401, 403))):
        return False
    data = response.get("data") if isinstance(response.get("data"), dict) else {}
    if (
        used_uuid_lookup
        and status_code == 200
        and data.get("success") is True
        and "dataRecord" in data
        and data.get("dataRecord") is None
        and not data.get("data")
        and not data.get("response")
    ):
        return True
    msg = str(data.get("message") or response.get("error") or "").lower()
    not_found_markers = ("not found", "no encontrado", "no existe", "does not exist")
    if data.get("success") is False and any(m in msg for m in not_found_markers):
        return True
    return False


def resolve_uncertain_invoice_for_retry(invoice, *, actor=None, document_number: int | None = None) -> dict:
    """Recuperación segura de una factura UNCERTAIN (Por conciliar).

    1. Consulta MATIAS por UUID (y ZipKey/trackId si aplica).
    2. Si MATIAS responde 'accepted': la concilia a VALIDATED (nunca re-emite).
    3. Si MATIAS responde 'rejected': libera recursos y la marca REJECTED (lista para re-preparar).
    4. Si MATIAS confirma explícitamente que NO existe (404 / not found): libera recursos,
       marca el intento previo FAILED con trazabilidad, rota un nuevo document_uuid y devuelve
       la factura a DRAFT para preparar un nuevo envío seguro.
    5. Ante cualquier timeout, error 5xx o respuesta ambigua: permanece UNCERTAIN (fail-closed).
    """
    from apps.audit.models import AuditLog
    from apps.audit.services import write_audit_log
    from apps.dian.fiscal_engine import query_matias_status

    if invoice.status != SalesInvoice.STATUS_UNCERTAIN:
        return {"action": "not_uncertain", "invoice": invoice}

    attempt = (
        invoice.emission_attempts.order_by("-attempt_number")
        .select_related("company")
        .first()
    )
    if attempt is None or attempt.simulated:
        return {"action": "still_uncertain", "invoice": invoice, "reason": "no_real_attempt"}

    connection, link = _connection(attempt.company)
    token = decrypt_secret(connection.encrypted_access_token)
    client_uuid = link.matias_client_uuid if link else ""
    zip_key = str((attempt.response_summary or {}).get("zip_key") or "")
    track_id = invoice.cufe if attempt.dian_status_code == "98" and invoice.cufe else ""

    lookups: list[str] = []
    for candidate in (attempt.matias_uuid, str(attempt.document_uuid or ""), str(invoice.document_uuid or "")):
        c = str(candidate or "").strip()
        if c and c not in lookups:
            lookups.append(c)

    if not lookups and not zip_key and not track_id:
        return {"action": "still_uncertain", "invoice": invoice, "reason": "missing_lookup_uuid"}

    primary_lookup = lookups[0] if lookups else ""
    q_res = query_matias_status(
        connection,
        token=token,
        client_uuid=client_uuid,
        lookup_uuid=primary_lookup,
        track_id=track_id,
        zip_key=zip_key,
    )
    classification = q_res.get("classification")
    extracted = q_res.get("extracted") or {}
    data = extracted.get("primary") or {}
    raw_resp = q_res.get("response") or {}

    if classification == "accepted":
        _apply_accepted(invoice, attempt, data, actor=actor)
        InvoiceEmissionAttempt.objects.filter(pk=attempt.pk).update(
            status=InvoiceEmissionAttempt.STATUS_VALIDATED,
            matias_uuid=extracted.get("shipping_history_uuid") or attempt.matias_uuid,
            updated_at=timezone.now(),
        )
        invoice.refresh_from_db()
        return {"action": "reconciled_accepted", "invoice": invoice}

    if classification == "rejected":
        release_resources(invoice)
        SalesInvoice.objects.filter(pk=invoice.pk).update(
            status=SalesInvoice.STATUS_REJECTED,
            updated_at=timezone.now(),
        )
        InvoiceEmissionAttempt.objects.filter(pk=attempt.pk).update(
            status=InvoiceEmissionAttempt.STATUS_REJECTED,
            matias_uuid=extracted.get("shipping_history_uuid") or attempt.matias_uuid,
            updated_at=timezone.now(),
        )
        invoice.refresh_from_db()
        return {"action": "reconciled_rejected", "invoice": invoice}

    # Confirmar ausencia explícita en todos los UUIDs distintos asociados a la factura
    used_uuid_lookup = not zip_key and not track_id
    if not _response_confirms_not_found(raw_resp, used_uuid_lookup=used_uuid_lookup):
        return {
            "action": "still_uncertain",
            "invoice": invoice,
            "reason": f"provider_status_{raw_resp.get('status_code')}",
        }
    for extra_uuid in lookups[1:]:
        extra_res = query_matias_status(
            connection,
            token=token,
            client_uuid=client_uuid,
            lookup_uuid=extra_uuid,
        )
        if extra_res.get("classification") == "accepted":
            _apply_accepted(invoice, attempt, (extra_res.get("extracted") or {}).get("primary") or {}, actor=actor)
            invoice.refresh_from_db()
            return {"action": "reconciled_accepted", "invoice": invoice}
        if extra_res.get("classification") == "rejected":
            release_resources(invoice)
            SalesInvoice.objects.filter(pk=invoice.pk).update(status=SalesInvoice.STATUS_REJECTED, updated_at=timezone.now())
            invoice.refresh_from_db()
            return {"action": "reconciled_rejected", "invoice": invoice}
        if not _response_confirms_not_found(extra_res.get("response"), used_uuid_lookup=True):
            return {
                "action": "still_uncertain",
                "invoice": invoice,
                "reason": f"extra_uuid_unconfirmed_{extra_uuid}",
            }

    # Si se especificó un consecutivo explícito, verificar que no colisione localmente
    if document_number is not None:
        from .fiscal import has_local_invoice_number_collision

        doc_num_int = int(document_number)
        latest_prep = invoice.preparations.order_by("-created_at").first()
        prep_prefix = latest_prep.prefix if latest_prep else (invoice.prefix or "")
        prep_res_num = latest_prep.resolution_number if latest_prep else ""
        if has_local_invoice_number_collision(
            invoice.company,
            environment=invoice.company.environment,
            prefix=prep_prefix,
            document_number=doc_num_int,
            resolution_number=prep_res_num,
            exclude_invoice_id=invoice.pk,
        ):
            return {
                "action": "still_uncertain",
                "invoice": invoice,
                "reason": f"local_document_number_collision_{prep_prefix}{doc_num_int}",
            }

    old_uuid = str(invoice.document_uuid or "")
    new_uuid = uuid.uuid4()
    release_resources(invoice)
    with transaction.atomic():
        locked = SalesInvoice.objects.select_for_update().get(pk=invoice.pk)
        if locked.status != SalesInvoice.STATUS_UNCERTAIN:
            return {"action": "not_uncertain", "invoice": locked}
        locked.preparations.filter(status=InvoiceFiscalPreparation.STATUS_PREPARED).update(
            status=InvoiceFiscalPreparation.STATUS_INVALIDATED,
            invalidated_at=timezone.now(),
        )
        locked.emission_attempts.filter(status=InvoiceEmissionAttempt.STATUS_UNCERTAIN).update(
            status=InvoiceEmissionAttempt.STATUS_FAILED,
            message=(
                f"Verificado en MATIAS por UUID ({', '.join(lookups)}): no existe (HTTP {raw_resp.get('status_code')}). "
                f"Liberada para nueva preparación segura con UUID {new_uuid}."
            )[:2000],
            updated_at=timezone.now(),
        )
        locked.status = SalesInvoice.STATUS_DRAFT
        locked.document_uuid = new_uuid
        locked.last_error = ""
        locked.save(update_fields=["status", "document_uuid", "last_error", "updated_at"])

    write_audit_log(
        actor=actor,
        tenant=invoice.company.tenant,
        action="invoice_uncertain_safely_released",
        entity="invoicing.SalesInvoice",
        entity_id=None,
        status=AuditLog.STATUS_WARNING,
        message=f"Factura {invoice.pk} verificada como inexistente en MATIAS y liberada para nueva preparación.",
        metadata={
            "invoice_id": str(invoice.pk),
            "checked_uuids": lookups,
            "old_document_uuid": old_uuid,
            "new_document_uuid": str(new_uuid),
            "requested_document_number": document_number,
            "http_status": raw_resp.get("status_code"),
        },
    )
    invoice.refresh_from_db()
    return {"action": "released_for_retry", "invoice": invoice, "new_document_uuid": str(new_uuid)}
