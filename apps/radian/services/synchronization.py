from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from apps.companies.models import Company
from apps.invoicing.models import SalesInvoice
from apps.radian.models import RadianDocument, RadianEvent, RadianSyncState

from .configuration import get_or_create_radian_config
from .matias_client import call_matias_radian

MATIAS_EVENT_TYPE_TO_CODE = {
    1: "030",
    2: "031",
    3: "032",
    4: "033",
    5: "034",
    "030": "030",
    "031": "031",
    "032": "032",
    "033": "033",
    "034": "034",
}


def _parse_matias_date(value: Any) -> date | None:
    if not value:
        return None
    raw = str(value).strip()
    if re_match := parse_date(raw):
        return re_match
    for fmt in ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw[:10], fmt).date()
        except ValueError:
            continue
    dt = parse_datetime(raw)
    return dt.date() if dt else None


def _parse_matias_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip()
    dt = parse_datetime(raw)
    if dt:
        return dt if timezone.is_aware(dt) else timezone.make_aware(dt)
    for fmt in ("%d-%m-%Y %I:%M:%S %p", "%d-%m-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            parsed = datetime.strptime(raw, fmt)
            return timezone.make_aware(parsed)
        except ValueError:
            continue
    return None


def compute_document_radian_state(doc: RadianDocument) -> str:
    """Calcula el estado comercial RADIAN a partir de eventos aceptados y elegibilidad."""
    if doc.import_status in {RadianDocument.IMPORT_PENDING, RadianDocument.IMPORT_PROCESSING}:
        return RadianDocument.STATE_PENDING_030
    if doc.import_status == RadianDocument.IMPORT_FAILED:
        return RadianDocument.STATE_REQUIRES_ATTENTION
    if not doc.is_credit_eligible or doc.payment_form == RadianDocument.PAYMENT_CASH:
        return RadianDocument.STATE_NOT_APPLICABLE
    if doc.import_status == RadianDocument.IMPORT_SKIPPED:
        return RadianDocument.STATE_NOT_APPLICABLE

    events = {e.event_code: e for e in doc.events.all()}
    if any(e.status in {RadianEvent.STATUS_REJECTED, RadianEvent.STATUS_UNKNOWN} for e in events.values()):
        # Si hay un evento rechazado/incierto y no existe uno final válido, requiere revisión.
        if not (
            (events.get("033") and events["033"].status == RadianEvent.STATUS_ACCEPTED)
            or (events.get("034") and events["034"].status == RadianEvent.STATUS_ACCEPTED)
            or (events.get("031") and events["031"].status == RadianEvent.STATUS_ACCEPTED)
        ):
            return RadianDocument.STATE_REQUIRES_ATTENTION

    if events.get("031") and events["031"].status == RadianEvent.STATUS_ACCEPTED:
        return RadianDocument.STATE_CLAIMED_031
    if events.get("033") and events["033"].status == RadianEvent.STATUS_ACCEPTED:
        return RadianDocument.STATE_ACCEPTED_033
    if events.get("034") and events["034"].status == RadianEvent.STATUS_ACCEPTED:
        return RadianDocument.STATE_TACIT_034
    if events.get("032") and events["032"].status == RadianEvent.STATUS_ACCEPTED:
        return RadianDocument.STATE_RECEIVED_032
    if events.get("030") and events["030"].status == RadianEvent.STATUS_ACCEPTED:
        return RadianDocument.STATE_ACKED_030
    return RadianDocument.STATE_PENDING_030


def _infer_payment_eligibility(status_reason: str, raw: dict[str, Any]) -> tuple[str, bool]:
    reason_lower = (status_reason or "").lower()
    if "contado" in reason_lower or "sin medio de pago" in reason_lower:
        return RadianDocument.PAYMENT_CASH, False
    if "nota crédito" in reason_lower or "nota débito" in reason_lower or "no soportado" in reason_lower:
        return RadianDocument.PAYMENT_UNKNOWN, False
    payment_form = str(raw.get("payment_form") or "").lower()
    if payment_form in {"1", "cash", "contado"}:
        return RadianDocument.PAYMENT_CASH, False
    return RadianDocument.PAYMENT_CREDIT, True


def upsert_reception_record(company: Company, environment: str, row: dict[str, Any]) -> RadianDocument:
    """Actualiza o crea una recepción RADIAN y sus eventos desde la respuesta de MATIAS."""
    cufe = str(row.get("cufe_cude") or "").strip().lower()
    if not cufe:
        raise ValueError("La recepción de MATIAS no contiene cufe_cude.")

    people = row.get("people") if isinstance(row.get("people"), dict) else {}
    status_reason = str(row.get("status_reason") or "")
    import_status = str(row.get("import_status") or RadianDocument.IMPORT_COMPLETED)
    payment_form, is_credit = _infer_payment_eligibility(status_reason, row)

    total = Decimal(str(row.get("total") or "0.00"))
    doc, _ = RadianDocument.objects.update_or_create(
        company=company,
        environment=environment,
        direction=RadianDocument.DIRECTION_RECEIVED,
        cufe_cude=cufe,
        defaults={
            "matias_reception_id": int(row["id"]) if row.get("id") else None,
            "folio": str(row.get("folio") or ""),
            "issue_date": _parse_matias_date(row.get("issue_date")),
            "total_amount": total,
            "origin": str(row.get("document_origin") or RadianDocument.ORIGIN_IMPORTED),
            "import_status": import_status,
            "status_reason": status_reason,
            "payment_form": payment_form,
            "is_credit_eligible": is_credit,
            "issuer_nit": str(people.get("dni") or ""),
            "issuer_name": str(people.get("company_name") or ""),
            "issuer_email": str(people.get("email") or ""),
            "receiver_nit": company.nit,
            "receiver_name": company.legal_name,
            "raw_metadata": row,
            "last_synced_at": timezone.now(),
            "is_deleted": False,
        },
    )

    events = row.get("events") or []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        raw_code = ev.get("code") or ev.get("type_event_id")
        event_code = MATIAS_EVENT_TYPE_TO_CODE.get(raw_code)
        if not event_code:
            continue
        event_status = str(ev.get("document_status") or RadianEvent.STATUS_PENDING).upper()
        event_at = _parse_matias_datetime(ev.get("date_event"))
        RadianEvent.objects.update_or_create(
            document=doc,
            event_code=event_code,
            defaults={
                "company": company,
                "environment": environment,
                "matias_event_id": int(ev["id"]) if ev.get("id") else None,
                "event_number": str(ev.get("event_number") or ""),
                "cude": str(ev.get("cude") or ""),
                "status": event_status,
                "notes": str(ev.get("description") or "")[:255],
                "event_at": event_at,
                "dian_response_payload": ev,
            },
        )

    doc.radian_state = compute_document_radian_state(doc)
    doc.save(update_fields=["radian_state", "updated_at"])

    # Actualizar plazo de 3 días hábiles si ya existe evento 032 aceptado.
    from .deadlines import sync_document_deadline

    sync_document_deadline(doc)
    return doc


def sync_received_documents(
    company: Company,
    *,
    query: str = "",
    track_id: str = "",
    limit: int = 20,
    include_details: bool = True,
) -> list[RadianDocument]:
    """Sincroniza recepciones desde GET /events/document-receptions."""
    config = get_or_create_radian_config(company)
    params = [f"limit={min(max(limit, 1), 50)}"]
    if track_id:
        params.append(f"trackId={track_id}")
    elif query:
        from urllib.parse import quote

        params.append(f"query={quote(query)}")

    res = call_matias_radian(company, f"/events/document-receptions?{'&'.join(params)}", method="GET")
    rows = ((res.get("data") or {}).get("dataRecords") or {}).get("data") or []
    docs: list[RadianDocument] = []
    with transaction.atomic():
        for row in rows:
            if not isinstance(row, dict) or not row.get("cufe_cude"):
                continue
            detail_row = row
            if include_details and row.get("id"):
                try:
                    detail_res = call_matias_radian(
                        company,
                        f"/events/document-receptions/{int(row['id'])}",
                        method="GET",
                    )
                    detail_list = ((detail_res.get("data") or {}).get("dataRecords") or {}).get("data") or []
                    if detail_list and isinstance(detail_list[0], dict):
                        detail_row = detail_list[0]
                except Exception:
                    detail_row = row
            docs.append(upsert_reception_record(company, config.environment, detail_row))

        RadianSyncState.objects.update_or_create(
            company=company,
            environment=config.environment,
            sync_type="receptions",
            defaults={
                "last_synced_at": timezone.now(),
                "last_status": "ok",
                "last_error": "",
            },
        )
    return docs


def sync_issued_credit_invoices(company: Company) -> list[RadianDocument]:
    """Sincroniza facturas electrónicas emitidas a crédito por la empresa hacia RadianDocument."""
    config = get_or_create_radian_config(company)
    env = config.environment
    invoices = (
        SalesInvoice.objects.filter(
            company=company,
            environment=env,
            status=SalesInvoice.STATUS_VALIDATED,
            payment_terms=SalesInvoice.PAYMENT_CREDIT,
        )
        .exclude(cufe="")
        .order_by("-validated_at", "-created_at")[:100]
    )
    synced: list[RadianDocument] = []
    for inv in invoices:
        issue_dt = inv.validated_at or inv.sent_at or inv.created_at
        doc, _ = RadianDocument.objects.update_or_create(
            company=company,
            environment=env,
            direction=RadianDocument.DIRECTION_ISSUED,
            cufe_cude=inv.cufe.lower(),
            defaults={
                "sales_invoice": inv,
                "document_type_code": "01",
                "folio": inv.fiscal_number or f"{inv.prefix or ''}{inv.number or ''}",
                "issue_date": issue_dt.date() if issue_dt else None,
                "due_date": inv.credit_due_date,
                "payment_form": RadianDocument.PAYMENT_CREDIT,
                "payment_means_code": "",
                "currency": inv.currency or "COP",
                "subtotal_amount": inv.subtotal_net,
                "tax_amount": inv.tax_total,
                "total_amount": inv.total,
                "issuer_nit": company.nit,
                "issuer_name": company.legal_name,
                "receiver_nit": inv.customer_dni,
                "receiver_name": inv.customer_name,
                "origin": RadianDocument.ORIGIN_ISSUED,
                "import_status": RadianDocument.IMPORT_COMPLETED,
                "is_credit_eligible": True,
                "last_synced_at": timezone.now(),
            },
        )
        doc.radian_state = compute_document_radian_state(doc)
        doc.save(update_fields=["radian_state", "updated_at"])
        synced.append(doc)
    return synced
