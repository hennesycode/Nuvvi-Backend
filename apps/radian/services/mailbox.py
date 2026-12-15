from __future__ import annotations

from typing import Any

from django.db import transaction
from django.utils.dateparse import parse_datetime

from apps.companies.models import Company
from apps.radian.models import RadianDocument, RadianMailboxMessage, RadianSyncState

from .configuration import get_or_create_radian_config
from .matias_client import call_matias_radian


def sync_mailbox_address(company: Company) -> dict[str, Any]:
    """Consulta la dirección del buzón empresarial (solo lectura en MATIAS)."""
    config = get_or_create_radian_config(company)
    res = call_matias_radian(company, "/events/mailbox/address", method="GET")
    record = (res.get("data") or {}).get("dataRecord") or {}
    config.mailbox_address = str(record.get("address") or "")
    config.mailbox_provisioned = bool(record.get("provisioned"))
    if record.get("reception_person_uuid"):
        config.default_reception_person_uuid = str(record["reception_person_uuid"])
    config.last_plan_status = "active"
    config.last_plan_message = ""
    config.save(
        update_fields=[
            "mailbox_address",
            "mailbox_provisioned",
            "default_reception_person_uuid",
            "last_plan_status",
            "last_plan_message",
            "updated_at",
        ]
    )
    return record


def sync_mailbox_quota(company: Company) -> dict[str, Any]:
    """Consulta el cupo de recepción (independiente del cupo de emisión)."""
    config = get_or_create_radian_config(company)
    res = call_matias_radian(company, "/events/mailbox/quota", method="GET")
    record = (res.get("data") or {}).get("dataRecord") or {}
    config.last_mailbox_quota = record
    config.save(update_fields=["last_mailbox_quota", "updated_at"])
    return record


def sync_mailbox_messages(
    company: Company,
    *,
    status: str = "",
    query: str = "",
    limit: int = 20,
) -> list[RadianMailboxMessage]:
    """Sincroniza la bandeja del buzón electrónico desde MATIAS."""
    config = get_or_create_radian_config(company)
    params = [f"limit={min(max(limit, 1), 50)}"]
    if status:
        params.append(f"status={status}")
    if query:
        from urllib.parse import quote

        params.append(f"query={quote(query)}")
    endpoint = f"/events/mailbox?{'&'.join(params)}"
    res = call_matias_radian(company, endpoint, method="GET")
    rows = ((res.get("data") or {}).get("dataRecords") or {}).get("data") or []

    synced: list[RadianMailboxMessage] = []
    with transaction.atomic():
        for row in rows:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            matias_id = int(row["id"])
            doc_info = row.get("document_reception") if isinstance(row.get("document_reception"), dict) else None
            linked_doc = None
            if doc_info and doc_info.get("id"):
                linked_doc = RadianDocument.objects.filter(
                    company=company,
                    environment=config.environment,
                    matias_reception_id=int(doc_info["id"]),
                ).first()

            msg, _ = RadianMailboxMessage.objects.update_or_create(
                company=company,
                environment=config.environment,
                matias_message_id=matias_id,
                defaults={
                    "from_email": str(row.get("from_email") or ""),
                    "subject": str(row.get("subject") or "")[:500],
                    "status": str(row.get("status") or "PENDING"),
                    "received_at": parse_datetime(row["received_at"]) if row.get("received_at") else None,
                    "has_attachments": bool(row.get("has_attachments")),
                    "error_message": str(row.get("error_message") or ""),
                    "reason_code": str(row.get("reason_code") or ""),
                    "is_held": bool(row.get("is_held")),
                    "can_retry": bool(row.get("can_retry")),
                    "document": linked_doc,
                    "raw_payload": row,
                },
            )
            synced.append(msg)

        RadianSyncState.objects.update_or_create(
            company=company,
            environment=config.environment,
            sync_type="mailbox",
            defaults={
                "last_status": "ok",
                "last_error": "",
            },
        )
    return synced


def get_mailbox_message_detail(company: Company, matias_message_id: int) -> dict[str, Any]:
    config = get_or_create_radian_config(company)
    res = call_matias_radian(company, f"/events/mailbox/{matias_message_id}", method="GET")
    record = (res.get("data") or {}).get("dataRecord") or {}
    if record:
        RadianMailboxMessage.objects.filter(
            company=company,
            environment=config.environment,
            matias_message_id=matias_message_id,
        ).update(
            to_email=str(record.get("to_email") or ""),
            processed_at=parse_datetime(record["processed_at"]) if record.get("processed_at") else None,
            raw_payload=record,
        )
    return record


def retry_mailbox_message(company: Company, matias_message_id: int) -> dict[str, Any]:
    config = get_or_create_radian_config(company)
    res = call_matias_radian(company, f"/events/mailbox/{matias_message_id}/retry", method="POST", payload={})
    RadianMailboxMessage.objects.filter(
        company=company,
        environment=config.environment,
        matias_message_id=matias_message_id,
    ).update(status="PENDING", can_retry=False)
    return res.get("data") or {}
