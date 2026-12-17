from __future__ import annotations

from decimal import Decimal, InvalidOperation

import re

from django.db import transaction
from django.db.models import Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.billing.services import get_quota_snapshot, quota_error_payload
from apps.companies.serializers import fetch_catalogs
from apps.contacts.models import CommercialContact
from apps.contacts.serializers import CommercialContactSerializer
from apps.inventory.models import InventoryUnit, Product, ProductTax, ProductVariant, StockBalance, StorageLocation
from apps.invoicing.documents import document_availability, get_document_storage
from apps.invoicing.emission import EmissionError, reconcile_attempt, start_emission
from apps.invoicing.fiscal import FiscalError, latest_preparation, prepare_invoice
from apps.invoicing.models import ElectronicNote, ElectronicNoteDocument, InvoiceDocument, NumberingRangeSnapshot, SalesInvoice
from apps.invoicing.notes import NoteError, get_note_catalogs, save_note_draft
from apps.invoicing.notes_documents import note_document_availability
from apps.invoicing.notes_emission import reconcile_note_attempt, start_note_emission
from apps.invoicing.serializers import InvoiceDraftInputSerializer, SalesInvoiceSerializer, save_draft
from apps.invoicing.views_notes import ElectronicNoteSerializer
from apps.radian.models import RadianDocument
from apps.radian.serializers import RadianDocumentSerializer, RadianEventSerializer
from apps.radian.services.events import send_individual_event, send_tacit_acceptance_034
from apps.radian.services.matias_client import RadianIntegrationError
from apps.radian.services.synchronization import sync_received_documents

from .authentication import ApiKeyAuthentication, HasValidApiKey
from .webhook_service import dispatch_webhook_event


class BaseV1ApiView(APIView):
    authentication_classes = [ApiKeyAuthentication]
    permission_classes = [HasValidApiKey]


def _serialize_variant(variant: ProductVariant, stock_map: dict[int, Decimal] | None = None) -> dict:
    product = variant.product
    taxes = [
        {
            "tax_id": t.tax_id,
            "code": t.code,
            "name": t.name,
            "rate": f"{t.rate:.4f}",
            "fixed_amount": f"{t.fixed_amount:.4f}",
        }
        for t in product.taxes.all()
    ]
    return {
        "variant_id": variant.id,
        "product_id": product.id,
        "name": product.name,
        "description": product.description,
        "sku": variant.sku,
        "barcode": variant.barcode,
        "base_price": f"{variant.base_price:.4f}",
        "final_price": f"{variant.final_price:.4f}",
        "price_includes_tax": variant.price_includes_tax,
        "tax_behavior": product.tax_behavior,
        "unit": (
            {
                "id": product.unit_id,
                "code": product.unit.code,
                "name": product.unit.name,
            }
            if product.unit
            else None
        ),
        "taxes": taxes,
        "stock_available": f"{(stock_map or {}).get(variant.id, Decimal('0')):.3f}",
        "is_active": variant.is_active and product.is_active,
    }


class V1CatalogsView(BaseV1ApiView):
    """Catálogos fiscales DIAN, unidades, impuestos, resoluciones y cupo de la empresa."""

    def get(self, request):
        company = request.api_company
        catalogs = fetch_catalogs(company.environment)
        units = [
            {"id": u.id, "code": u.code, "name": u.name, "matias_unit_id": u.matias_unit_id}
            for u in InventoryUnit.objects.filter(company=company, is_active=True).order_by("name")
        ]
        res_snapshot = NumberingRangeSnapshot.objects.filter(
            company=company,
            environment=company.environment,
            document_type=7,
            kind=NumberingRangeSnapshot.KIND_RESOLUTIONS,
            success=True,
        ).first()
        resolutions = (res_snapshot.payload or {}).get("resolutions", []) if res_snapshot else []
        return Response(
            {
                "company": {
                    "id": str(company.pk),
                    "legal_name": company.legal_name,
                    "nit": company.nit,
                    "environment": company.environment,
                },
                "quota": get_quota_snapshot(company),
                "dian_catalogs": catalogs,
                "units": units,
                "numbering_ranges": resolutions,
                "note_catalogs": get_note_catalogs(company),
                "radian_events": [
                    {"code": "030", "label": "Acuse de recibo de factura electrónica"},
                    {"code": "031", "label": "Reclamo de la factura electrónica"},
                    {"code": "032", "label": "Recibo del bien o prestación del servicio"},
                    {"code": "033", "label": "Aceptación expresa"},
                    {"code": "034", "label": "Aceptación tácita"},
                ],
            }
        )


class V1CustomersView(BaseV1ApiView):
    """Listar y crear clientes/adquirientes de la empresa."""

    def get(self, request):
        company = request.api_company
        qs = CommercialContact.objects.filter(tenant_id=company.tenant_id, is_active=True).order_by("-created_at")
        search = (request.query_params.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(company_name__icontains=search) | Q(dni__icontains=search) | Q(email__icontains=search))
        items = list(qs[:100])
        return Response({"results": CommercialContactSerializer(items, many=True).data})

    def post(self, request):
        company = request.api_company
        payload = dict(request.data)
        payload["tenant"] = str(company.tenant_id)
        payload.setdefault("contact_type", CommercialContact.TYPE_CUSTOMER)
        serializer = CommercialContactSerializer(data=payload)
        serializer.is_valid(raise_exception=True)
        contact = serializer.save(tenant=company.tenant, created_by=request.user)
        return Response(CommercialContactSerializer(contact).data, status=status.HTTP_201_CREATED)


class V1ProductsView(BaseV1ApiView):
    """Listar y crear productos con precios, unidad e impuestos (IVA/INC)."""

    def get(self, request):
        company = request.api_company
        qs = (
            ProductVariant.objects.select_related("product", "product__unit")
            .prefetch_related("product__taxes")
            .filter(company=company, is_active=True, product__is_active=True)
            .order_by("product__name", "id")
        )
        search = (request.query_params.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(product__name__icontains=search) | Q(sku__icontains=search) | Q(barcode__icontains=search))
        variants = list(qs[:100])
        variant_ids = [v.id for v in variants]
        stock_map = {
            row["variant_id"]: row["total"]
            for row in StockBalance.objects.filter(company=company, variant_id__in=variant_ids)
            .values("variant_id")
            .annotate(total=Sum("quantity"))
        }
        return Response({"results": [_serialize_variant(v, stock_map) for v in variants]})

    def post(self, request):
        company = request.api_company
        name = " ".join(str(request.data.get("name") or "").split())
        sku = str(request.data.get("sku") or "").strip()
        if not name or not sku:
            return Response({"detail": "Los campos 'name' y 'sku' son obligatorios."}, status=status.HTTP_400_BAD_REQUEST)
        if ProductVariant.objects.filter(company=company, sku=sku).exists():
            return Response({"detail": f"Ya existe un producto con SKU '{sku}'."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            base_price = Decimal(str(request.data.get("base_price") or "0")).quantize(Decimal("0.0001"))
        except (InvalidOperation, ValueError):
            return Response({"detail": "base_price inválido."}, status=status.HTTP_400_BAD_REQUEST)
        if base_price < 0:
            return Response({"detail": "base_price no puede ser negativo."}, status=status.HTTP_400_BAD_REQUEST)

        unit = None
        unit_id = request.data.get("unit_id")
        unit_code = str(request.data.get("unit_code") or "").strip()
        if unit_id:
            unit = InventoryUnit.objects.filter(company=company, pk=unit_id).first()
        elif unit_code:
            unit = InventoryUnit.objects.filter(company=company, code__iexact=unit_code).first()
        else:
            unit = InventoryUnit.objects.filter(company=company, is_active=True).first()

        tax_behavior = str(request.data.get("tax_behavior") or Product.TAX_TAXED)
        if tax_behavior not in {Product.TAX_TAXED, Product.TAX_EXEMPT, Product.TAX_EXCLUDED}:
            return Response({"detail": "tax_behavior inválido (taxed, exempt, excluded)."}, status=status.HTTP_400_BAD_REQUEST)

        price_includes_tax = bool(request.data.get("price_includes_tax", False))
        taxes_input = request.data.get("taxes") or []
        if tax_behavior != Product.TAX_TAXED and taxes_input:
            return Response({"detail": "Un producto exento o excluido no puede llevar impuestos."}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            product = Product.objects.create(
                company=company,
                created_by=request.user,
                name=name,
                description=str(request.data.get("description") or ""),
                unit=unit,
                product_type=Product.TYPE_SIMPLE,
                tax_behavior=tax_behavior,
                is_active=True,
            )
            total_rate = Decimal("0")
            fixed_sum = Decimal("0")
            for raw_tax in taxes_input:
                rate = Decimal(str(raw_tax.get("rate") or "0")).quantize(Decimal("0.0001"))
                fixed_amount = Decimal(str(raw_tax.get("fixed_amount") or "0")).quantize(Decimal("0.0001"))
                ProductTax.objects.create(
                    company=company,
                    product=product,
                    tax_id=str(raw_tax.get("tax_id") or "1"),
                    code=str(raw_tax.get("code") or "01"),
                    name=str(raw_tax.get("name") or "IVA"),
                    rate=rate,
                    fixed_amount=fixed_amount,
                )
                total_rate += rate
                fixed_sum += fixed_amount

            if price_includes_tax and total_rate > 0:
                net_base = (base_price / (Decimal("1") + (total_rate / Decimal("100")))).quantize(Decimal("0.0001"))
                tax_amount = (base_price - net_base).quantize(Decimal("0.0001"))
                final_price = base_price
            else:
                tax_amount = ((base_price * total_rate / Decimal("100")) + fixed_sum).quantize(Decimal("0.0001"))
                final_price = (base_price + tax_amount).quantize(Decimal("0.0001"))

            variant = ProductVariant.objects.create(
                company=company,
                created_by=request.user,
                product=product,
                sku=sku,
                barcode=str(request.data.get("barcode") or ""),
                is_default=True,
                base_price=base_price,
                final_price=final_price,
                tax_amount=tax_amount,
                price_includes_tax=price_includes_tax,
                is_active=True,
            )

        return Response(_serialize_variant(variant), status=status.HTTP_201_CREATED)


class V1InvoicesView(BaseV1ApiView):
    """Listar y crear facturas electrónicas (opcionalmente preparar y emitir en una sola llamada)."""

    def get(self, request):
        company = request.api_company
        qs = (
            SalesInvoice.objects.select_related("warehouse", "location")
            .prefetch_related("lines__taxes", "payments")
            .filter(company=company)
            .order_by("-created_at")
        )
        return Response({"results": SalesInvoiceSerializer(qs[:50], many=True).data})

    def post(self, request):
        company = request.api_company
        payload = dict(request.data)
        if not payload.get("location_id") and not payload.get("warehouse_id"):
            default_loc = (
                StorageLocation.objects.select_related("warehouse")
                .filter(company=company, is_active=True, warehouse__is_active=True)
                .order_by("-is_default", "id")
                .first()
            )
            if default_loc:
                payload["warehouse_id"] = default_loc.warehouse_id
                payload["location_id"] = default_loc.id
        serializer = InvoiceDraftInputSerializer(
            data=payload,
            context={"company": company, "role_label": "owner"},
        )
        serializer.is_valid(raise_exception=True)
        invoice, created = save_draft(serializer, actor=request.user)
        emit_now = bool(request.data.get("emit_now", False))
        if not emit_now:
            return Response(
                SalesInvoiceSerializer(invoice).data,
                status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
            )

        resolution_id = str(request.data.get("resolution_id") or "")
        if not resolution_id:
            snap = NumberingRangeSnapshot.objects.filter(
                company=company, environment=company.environment, document_type=7, kind=NumberingRangeSnapshot.KIND_RESOLUTIONS, success=True
            ).first()
            resolutions = (snap.payload or {}).get("resolutions", []) if snap else []
            if resolutions:
                resolution_id = str(resolutions[0].get("id") or resolutions[0].get("resolution_number") or "")

        try:
            prep = prepare_invoice(
                invoice,
                resolution_id=resolution_id,
                graphic_representation=bool(request.data.get("graphic_representation", True)),
                send_email=bool(request.data.get("send_email", False)),
                user=request.user,
                request=request,
            )
        except FiscalError as exc:
            if exc.code in ("quota_missing", "quota_exhausted"):
                dispatch_webhook_event(company, "quota.exhausted", get_quota_snapshot(company, document_type="Factura electrónica"))
                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Factura electrónica"),
                    status=402,
                )
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)

        if not prep.get("prepared"):
            if prep.get("quota_exhausted"):
                dispatch_webhook_event(company, "quota.exhausted", prep.get("quota_info") or {})
                return Response(prep, status=402)
            return Response({"detail": "Preparación bloqueada.", "invoice": SalesInvoiceSerializer(invoice).data, **prep}, status=422)

        preparation = latest_preparation(invoice)
        try:
            attempt = start_emission(
                invoice,
                preparation,
                actor=request.user,
                simulate=bool(request.data.get("simulate", False)),
                simulation_scenario=str(request.data.get("simulation_scenario") or "success"),
            )
        except EmissionError as exc:
            if exc.code in ("quota_missing", "quota_exhausted"):
                dispatch_webhook_event(company, "quota.exhausted", get_quota_snapshot(company, document_type="Factura electrónica"))
                return Response(
                    quota_error_payload(exc, code=exc.code, company=company, document_type="Factura electrónica"),
                    status=402,
                )
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)

        from apps.invoicing.tasks import process_emission_attempt as process_task

        transaction.on_commit(lambda: process_task.delay(str(attempt.pk)))
        return Response(
            {
                "invoice": SalesInvoiceSerializer(invoice).data,
                "emission": {"attempt_id": str(attempt.pk), "status": "queued", "attempt_number": attempt.attempt_number},
            },
            status=status.HTTP_202_ACCEPTED,
        )


class V1InvoiceDetailView(BaseV1ApiView):
    def get(self, request, invoice_id):
        company = request.api_company
        invoice = get_object_or_404(
            SalesInvoice.objects.select_related("warehouse", "location").prefetch_related("lines__taxes", "payments"),
            company=company,
            pk=invoice_id,
        )
        attempt = invoice.emission_attempts.order_by("-attempt_number").first()
        return Response(
            {
                "invoice": SalesInvoiceSerializer(invoice).data,
                "documents": document_availability(invoice),
                "latest_attempt": (
                    {
                        "id": str(attempt.pk),
                        "status": attempt.status,
                        "fiscal_number": attempt.fiscal_number,
                        "cufe": invoice.cufe,
                        "error_message": attempt.error_message,
                    }
                    if attempt
                    else None
                ),
            }
        )


class V1InvoicePrepareView(BaseV1ApiView):
    def post(self, request, invoice_id):
        company = request.api_company
        invoice = get_object_or_404(SalesInvoice, company=company, pk=invoice_id)
        try:
            prep = prepare_invoice(
                invoice,
                resolution_id=str(request.data.get("resolution_id") or ""),
                graphic_representation=bool(request.data.get("graphic_representation", True)),
                send_email=bool(request.data.get("send_email", False)),
                user=request.user,
                request=request,
            )
        except FiscalError as exc:
            if exc.code in ("quota_missing", "quota_exhausted"):
                return Response(quota_error_payload(exc, code=exc.code, company=company, document_type="Factura electrónica"), status=402)
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        if prep.get("quota_exhausted"):
            return Response(prep, status=402)
        return Response(prep)


class V1InvoiceIssueView(BaseV1ApiView):
    def post(self, request, invoice_id):
        company = request.api_company
        invoice = get_object_or_404(SalesInvoice, company=company, pk=invoice_id)
        preparation = latest_preparation(invoice)
        if not preparation:
            return Response({"detail": "Prepara la factura antes de emitir."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            attempt = start_emission(
                invoice,
                preparation,
                actor=request.user,
                simulate=bool(request.data.get("simulate", False)),
                simulation_scenario=str(request.data.get("simulation_scenario") or "success"),
            )
        except EmissionError as exc:
            if exc.code in ("quota_missing", "quota_exhausted"):
                dispatch_webhook_event(company, "quota.exhausted", get_quota_snapshot(company, document_type="Factura electrónica"))
                return Response(quota_error_payload(exc, code=exc.code, company=company, document_type="Factura electrónica"), status=402)
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        from apps.invoicing.tasks import process_emission_attempt as process_task

        transaction.on_commit(lambda: process_task.delay(str(attempt.pk)))
        return Response(
            {"attempt_id": str(attempt.pk), "status": "queued", "attempt_number": attempt.attempt_number},
            status=status.HTTP_202_ACCEPTED,
        )


class V1InvoiceReconcileView(BaseV1ApiView):
    def post(self, request, invoice_id):
        company = request.api_company
        invoice = get_object_or_404(SalesInvoice, company=company, pk=invoice_id)
        attempt = invoice.emission_attempts.order_by("-attempt_number").first()
        if not attempt:
            return Response({"detail": "No hay intento de emisión para conciliar."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            attempt = reconcile_attempt(attempt.pk, actor=request.user)
        except EmissionError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        invoice.refresh_from_db()
        return Response({"attempt_status": attempt.status, "invoice_status": invoice.status, "last_error": invoice.last_error})


class V1NotesView(BaseV1ApiView):
    """Listar y crear Notas Crédito y Notas Débito electrónicas."""

    def get(self, request):
        company = request.api_company
        qs = ElectronicNote.objects.prefetch_related("lines__taxes").filter(company=company).order_by("-created_at")
        return Response({"results": ElectronicNoteSerializer(qs[:50], many=True).data})

    def post(self, request):
        company = request.api_company
        source_invoice_id = request.data.get("source_invoice_id") or request.data.get("source_invoice")
        if not source_invoice_id:
            return Response({"detail": "source_invoice_id es obligatorio."}, status=status.HTTP_400_BAD_REQUEST)
        invoice = get_object_or_404(SalesInvoice, company=company, pk=source_invoice_id)
        try:
            note = save_note_draft(company=company, invoice=invoice, data=request.data, actor=request.user)
        except NoteError as exc:
            return Response({"detail": str(exc), "code": exc.code, **exc.details}, status=exc.status_code)

        if not bool(request.data.get("emit_now", False)):
            return Response(ElectronicNoteSerializer(note).data, status=status.HTTP_201_CREATED)

        try:
            attempt = start_note_emission(note, actor=request.user, simulate=bool(request.data.get("simulate", False)))
        except (FiscalError, NoteError) as exc:
            code = getattr(exc, "code", "note_error")
            if code in ("quota_missing", "quota_exhausted"):
                doc_label = "Nota crédito" if note.note_type == ElectronicNote.TYPE_CREDIT else "Nota débito"
                dispatch_webhook_event(company, "quota.exhausted", get_quota_snapshot(company, document_type=doc_label))
                return Response(quota_error_payload(exc, code=code, company=company, document_type=doc_label), status=402)
            return Response({"detail": str(exc), "code": code}, status=getattr(exc, "status_code", 400))

        note.refresh_from_db()
        return Response(
            {"note": ElectronicNoteSerializer(note).data, "attempt_id": str(attempt.pk), "attempt_status": attempt.status},
            status=status.HTTP_202_ACCEPTED,
        )


class V1NoteDetailView(BaseV1ApiView):
    def get(self, request, note_id):
        company = request.api_company
        note = get_object_or_404(ElectronicNote.objects.prefetch_related("lines__taxes"), company=company, pk=note_id)
        return Response({"note": ElectronicNoteSerializer(note).data, "documents": note_document_availability(note)})


class V1NoteIssueView(BaseV1ApiView):
    def post(self, request, note_id):
        company = request.api_company
        note = get_object_or_404(ElectronicNote, company=company, pk=note_id)
        try:
            attempt = start_note_emission(note, actor=request.user, simulate=bool(request.data.get("simulate", False)))
        except (FiscalError, NoteError) as exc:
            code = getattr(exc, "code", "note_error")
            if code in ("quota_missing", "quota_exhausted"):
                doc_label = "Nota crédito" if note.note_type == ElectronicNote.TYPE_CREDIT else "Nota débito"
                dispatch_webhook_event(company, "quota.exhausted", get_quota_snapshot(company, document_type=doc_label))
                return Response(quota_error_payload(exc, code=code, company=company, document_type=doc_label), status=402)
            return Response({"detail": str(exc), "code": code}, status=getattr(exc, "status_code", 400))
        note.refresh_from_db()
        return Response({"note": ElectronicNoteSerializer(note).data, "attempt_id": str(attempt.pk), "attempt_status": attempt.status}, status=status.HTTP_202_ACCEPTED)


class V1NoteReconcileView(BaseV1ApiView):
    def post(self, request, note_id):
        company = request.api_company
        note = get_object_or_404(ElectronicNote, company=company, pk=note_id)
        attempt = note.emission_attempts.order_by("-attempt_number").first()
        if not attempt:
            return Response({"detail": "No hay intento de emisión para conciliar."}, status=status.HTTP_400_BAD_REQUEST)
        attempt = reconcile_note_attempt(attempt.pk, actor=request.user)
        note.refresh_from_db()
        return Response({"attempt_status": attempt.status, "note_status": note.status, "cude": note.cude})


class V1RadianDocumentsView(BaseV1ApiView):
    def get(self, request):
        company = request.api_company
        docs = RadianDocument.objects.filter(
            company=company, environment=company.environment, is_deleted=False
        ).order_by("-created_at")[:50]
        return Response({"results": RadianDocumentSerializer(docs, many=True).data})


class V1RadianSyncView(BaseV1ApiView):
    def post(self, request):
        company = request.api_company
        try:
            result = sync_received_documents(company)
        except RadianIntegrationError as exc:
            return Response({"detail": exc.message, "code": exc.error_code}, status=exc.status_code or 400)
        return Response(result)


class V1RadianSendEventView(BaseV1ApiView):
    def post(self, request, document_id):
        company = request.api_company
        doc = get_object_or_404(RadianDocument, company=company, environment=company.environment, pk=document_id, is_deleted=False)
        event_code = str(request.data.get("event_code") or "").strip()
        if event_code not in {"030", "031", "032", "033"}:
            return Response({"detail": "event_code inválido (usa 030, 031, 032 o 033)."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            ev = send_individual_event(
                company,
                doc,
                event_code=event_code,
                notes=str(request.data.get("notes") or ""),
                claim_code=str(request.data.get("claim_code") or ""),
                reception_person_uuid=str(request.data.get("reception_person_uuid") or ""),
                source="api_v1",
            )
        except RadianIntegrationError as exc:
            return Response({"detail": exc.message, "code": exc.error_code}, status=exc.status_code or 400)

        if ev.status == "accepted":
            dispatch_webhook_event(
                company,
                "radian.event.accepted",
                {"document_id": str(doc.pk), "event_code": ev.event_code, "cude": ev.cude},
            )
        return Response(RadianEventSerializer(ev).data, status=status.HTTP_201_CREATED)


class V1InvoiceDocumentFileView(BaseV1ApiView):
    def get(self, request, invoice_id, document_id):
        company = request.api_company
        doc = get_object_or_404(InvoiceDocument, pk=document_id, invoice_id=invoice_id, company=company)
        if doc.status != InvoiceDocument.STATUS_AVAILABLE or not doc.storage_key:
            return Response({"detail": "El documento no está disponible."}, status=status.HTTP_404_NOT_FOUND)
        content = get_document_storage().get(doc.storage_key)
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", doc.name or f"documento-{doc.pk}.bin")
        response = HttpResponse(content, content_type=doc.mime_type or "application/octet-stream")
        response["Content-Disposition"] = f'attachment; filename="{safe_name}"'
        response["X-Content-Type-Options"] = "nosniff"
        return response


class V1NoteDocumentFileView(BaseV1ApiView):
    def get(self, request, note_id, document_id):
        company = request.api_company
        doc = get_object_or_404(ElectronicNoteDocument, pk=document_id, note_id=note_id, company=company)
        if doc.status != ElectronicNoteDocument.STATUS_AVAILABLE or not doc.storage_key:
            return Response({"detail": "El documento no está disponible."}, status=status.HTTP_404_NOT_FOUND)
        content = get_document_storage().get(doc.storage_key)
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", doc.name or f"nota-{doc.pk}.bin")
        response = HttpResponse(content, content_type=doc.mime_type or "application/octet-stream")
        response["Content-Disposition"] = f'attachment; filename="{safe_name}"'
        response["X-Content-Type-Options"] = "nosniff"
        return response


class V1RadianTacitAcceptanceView(BaseV1ApiView):
    def post(self, request, document_id):
        company = request.api_company
        doc = get_object_or_404(RadianDocument, company=company, environment=company.environment, pk=document_id, is_deleted=False)
        try:
            ev = send_tacit_acceptance_034(company, doc, notes=str(request.data.get("notes") or ""))
        except RadianIntegrationError as exc:
            return Response({"detail": exc.message, "code": exc.error_code}, status=exc.status_code or 400)
        if ev.status == "accepted":
            dispatch_webhook_event(
                company,
                "radian.event.accepted",
                {"document_id": str(doc.pk), "event_code": ev.event_code, "cude": ev.cude},
            )
        return Response(RadianEventSerializer(ev).data, status=status.HTTP_201_CREATED)
