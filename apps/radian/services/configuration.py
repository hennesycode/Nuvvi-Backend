from __future__ import annotations

import json
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.companies.models import Company
from apps.radian.models import RadianCompanyConfig, RadianReceptionPerson

from .matias_client import RadianIntegrationError, call_matias_radian

RADIAN_EVENT_TYPE_DOCUMENT_ID = 12


def get_or_create_radian_config(company: Company) -> RadianCompanyConfig:
    env = "production" if company.environment == "production" else "sandbox"
    config, _ = RadianCompanyConfig.objects.get_or_create(
        company=company,
        environment=env,
        defaults={
            "is_enabled": True,
            "send_events_auto": False,
        },
    )
    return config


def _upsert_people_from_matias(company: Company, data_record: dict[str, Any]) -> RadianCompanyConfig:
    config = get_or_create_radian_config(company)
    env = config.environment
    send_events = bool(data_record.get("send_events", False))
    default_uuid = str(data_record.get("default_person_uuid") or "")
    people = data_record.get("people") or []

    seen_uuids: list[str] = []
    with transaction.atomic():
        for item in people:
            if not isinstance(item, dict) or not item.get("uuid"):
                continue
            p_uuid = str(item["uuid"])
            seen_uuids.append(p_uuid)
            ident_doc = item.get("identity_document") if isinstance(item.get("identity_document"), dict) else {}
            RadianReceptionPerson.objects.update_or_create(
                company=company,
                environment=env,
                matias_uuid=p_uuid,
                defaults={
                    "identity_document_id": int(item.get("identity_document_id") or ident_doc.get("id") or 1),
                    "identity_document_name": str(ident_doc.get("name") or ""),
                    "dni": str(item.get("dni") or ""),
                    "dv": str(item.get("dv") or ""),
                    "first_name": str(item.get("first_name") or ""),
                    "last_name": str(item.get("last_name") or ""),
                    "email": str(item.get("email") or ""),
                    "job_title": str(item.get("job_title") or ""),
                    "department": str(item.get("department") or ""),
                    "is_default": bool(item.get("is_default") or p_uuid == default_uuid),
                    "is_active": True,
                },
            )
        if seen_uuids:
            RadianReceptionPerson.objects.filter(
                company=company,
                environment=env,
            ).exclude(matias_uuid__in=seen_uuids).update(is_active=False, is_default=False)
        else:
            RadianReceptionPerson.objects.filter(company=company, environment=env).update(
                is_active=False,
                is_default=False,
            )

        config.send_events_auto = send_events
        config.default_reception_person_uuid = default_uuid
        config.last_plan_status = "active"
        config.last_plan_message = ""
        config.last_synced_at = timezone.now()
        config.save(
            update_fields=[
                "send_events_auto",
                "default_reception_person_uuid",
                "last_plan_status",
                "last_plan_message",
                "last_synced_at",
                "updated_at",
            ]
        )
    return config


def sync_reception_people(company: Company) -> dict[str, Any]:
    """Sincroniza personas de recepción y modo de eventos desde MATIAS."""
    res = call_matias_radian(company, "/events/reception-people", method="GET")
    data_record = (res.get("data") or {}).get("dataRecord") or {}
    config = _upsert_people_from_matias(company, data_record)
    people = list(
        RadianReceptionPerson.objects.filter(
            company=company,
            environment=config.environment,
            is_active=True,
        ).order_by("-is_default", "first_name", "last_name")
    )
    return {"config": config, "people": people, "raw": data_record}


def create_reception_person(company: Company, payload: dict[str, Any]) -> RadianReceptionPerson:
    """Crea una persona de recepción en MATIAS (sin enviar campos prohibidos)."""
    clean_payload = {
        "identity_document_id": int(payload.get("identity_document_id") or 1),
        "dni": str(payload["dni"]).strip(),
        "first_name": str(payload["first_name"]).strip(),
        "last_name": str(payload["last_name"]).strip(),
    }
    if payload.get("dv"):
        clean_payload["dv"] = str(payload["dv"]).strip()
    if payload.get("email"):
        clean_payload["email"] = str(payload["email"]).strip()
    if payload.get("job_title"):
        clean_payload["job_title"] = str(payload["job_title"]).strip()
    if payload.get("department"):
        clean_payload["department"] = str(payload["department"]).strip()

    res = call_matias_radian(company, "/events/reception-people", method="POST", payload=clean_payload)
    record = (res.get("data") or {}).get("dataRecord") or {}
    sync_reception_people(company)
    # También intentar refrescar la dirección del buzón porque la primera persona lo aprovisiona.
    try:
        from .mailbox import sync_mailbox_address

        sync_mailbox_address(company)
    except RadianIntegrationError:
        pass
    person = RadianReceptionPerson.objects.filter(
        company=company,
        environment=get_or_create_radian_config(company).environment,
        matias_uuid=str(record.get("uuid") or ""),
    ).first()
    if not person:
        raise RadianIntegrationError("La persona fue registrada pero no pudo sincronizarse localmente.", status_code=502)
    return person


def update_reception_person(company: Company, person_uuid: str, payload: dict[str, Any]) -> RadianReceptionPerson:
    allowed_fields = ("identity_document_id", "dni", "dv", "first_name", "last_name", "email", "job_title", "department")
    clean_payload = {k: payload[k] for k in allowed_fields if k in payload and payload[k] is not None}
    call_matias_radian(company, f"/events/reception-people/{person_uuid}", method="PUT", payload=clean_payload)
    sync_reception_people(company)
    config = get_or_create_radian_config(company)
    person = RadianReceptionPerson.objects.filter(
        company=company,
        environment=config.environment,
        matias_uuid=person_uuid,
        is_active=True,
    ).first()
    if not person:
        raise RadianIntegrationError("Persona de recepción no encontrada.", status_code=404)
    return person


def delete_reception_person(company: Company, person_uuid: str) -> RadianCompanyConfig:
    res = call_matias_radian(company, f"/events/reception-people/{person_uuid}", method="DELETE")
    data_record = (res.get("data") or {}).get("dataRecord") or {}
    return _upsert_people_from_matias(company, data_record)


def set_default_reception_person(company: Company, person_uuid: str) -> RadianCompanyConfig:
    res = call_matias_radian(company, f"/events/reception-people/{person_uuid}/default", method="POST", payload={})
    data_record = (res.get("data") or {}).get("dataRecord") or {}
    return _upsert_people_from_matias(company, data_record)


def set_events_mode(company: Company, *, send_events: bool) -> RadianCompanyConfig:
    res = call_matias_radian(
        company,
        "/events/reception-people/mode",
        method="PUT",
        payload={"send_events": bool(send_events)},
    )
    data_record = (res.get("data") or {}).get("dataRecord") or {}
    return _upsert_people_from_matias(company, data_record)


def sync_event_numbering(company: Company) -> dict[str, Any]:
    """Consulta resoluciones activas en MATIAS y detecta numeración para eventos (type_document_id = 12)."""
    res = call_matias_radian(company, "/resolutions?active=1&limit=50", method="GET")
    data = res.get("data") or {}
    records = (data.get("dataRecords") or {}).get("data") or data.get("data") or []
    event_ranges = [
        r for r in records
        if isinstance(r, dict) and int(r.get("type_document_id") or 0) == RADIAN_EVENT_TYPE_DOCUMENT_ID
    ]
    config = get_or_create_radian_config(company)
    if event_ranges:
        first = event_ranges[0]
        config.active_event_numbering_id = int(first.get("id")) if first.get("id") else None
        config.active_event_prefix = str(first.get("prefix") or "EV")
        config.active_event_resolution_number = str(first.get("resolution_number") or "")
        config.save(
            update_fields=[
                "active_event_numbering_id",
                "active_event_prefix",
                "active_event_resolution_number",
                "updated_at",
            ]
        )
    return {
        "has_active_numbering": bool(event_ranges),
        "ranges": event_ranges,
        "config": config,
    }


def register_event_numbering(company: Company, payload: dict[str, Any]) -> dict[str, Any]:
    """Registra numeración interna de eventos de recepción (type_document_id = 12)."""
    records = {
        "type_document_id": RADIAN_EVENT_TYPE_DOCUMENT_ID,
        "resolution_number": str(payload.get("resolution_number") or "0"),
        "prefix": str(payload.get("prefix") or "EV").strip().upper(),
        "invoice_name": str(payload.get("invoice_name") or "EVENTOS DE RECEPCION RADIAN"),
        "range_from": int(payload.get("range_from") or 1),
        "range_up": int(payload.get("range_up") or 9999999),
        "date_from": str(payload.get("date_from") or timezone.localdate().isoformat()),
        "date_up": str(payload.get("date_up") or f"{timezone.localdate().year + 5}-12-31"),
        "initial_number": int(payload.get("initial_number") or 1),
        "active": 1,
    }
    res = call_matias_radian(
        company,
        "/resolutions",
        method="POST",
        payload={"records": json.dumps(records)},
    )
    sync_result = sync_event_numbering(company)
    return {"matias_response": res.get("data") or {}, **sync_result}


def get_radian_membership_quota(company: Company) -> dict[str, Any]:
    """Consulta el resumen de membresía MATIAS (GET /memberships/summary) separado del buzón."""
    res = call_matias_radian(company, "/memberships/summary", method="GET")
    data = res.get("data") or {}
    return data.get("dataRecord") or data


def bootstrap_radian_for_company(company: Company, *, sync_remote: bool = True) -> dict[str, Any]:
    """Activación simplificada y verificación de requisitos RADIAN (recepción vs emisión)."""
    from .mailbox import sync_mailbox_address, sync_mailbox_quota
    from .matias_client import resolve_matias_context

    ctx = resolve_matias_context(company)
    config = get_or_create_radian_config(company)
    has_connection = bool(ctx["token"])
    has_client_uuid = bool(ctx["client_uuid"])
    remote_mode_mismatch = False
    membership_summary: dict[str, Any] = {}

    if sync_remote and has_connection:
        try:
            remote_people = sync_reception_people(company)
            remote_send_events = bool((remote_people.get("raw") or {}).get("send_events", False))
            if remote_send_events:
                remote_mode_mismatch = True
        except RadianIntegrationError:
            pass
        try:
            sync_mailbox_address(company)
        except RadianIntegrationError:
            pass
        try:
            sync_mailbox_quota(company)
        except RadianIntegrationError:
            pass
        try:
            sync_event_numbering(company)
        except RadianIntegrationError:
            pass
        try:
            membership_summary = get_radian_membership_quota(company)
        except RadianIntegrationError:
            membership_summary = {}
        config.refresh_from_db()

    has_person = RadianReceptionPerson.objects.filter(
        company=company,
        environment=config.environment,
        is_active=True,
    ).exists()
    has_mailbox = bool(config.mailbox_provisioned and config.mailbox_address)
    has_numbering = bool(config.active_event_numbering_id)
    plan_ok = config.last_plan_status != "reception_not_in_plan"

    missing_reception: list[str] = []
    if not has_connection:
        missing_reception.append("Conexión MATIAS sin token PAT configurado.")
    if not plan_ok:
        missing_reception.append("El plan del proveedor no incluye recepción electrónica.")
    if not has_person:
        missing_reception.append("Registra la primera persona de recepción para activar el buzón.")

    missing_events = list(missing_reception)
    if not has_numbering:
        missing_events.append("Configura o sincroniza una numeración activa para eventos (tipo 12).")
    if remote_mode_mismatch:
        missing_events.append("MATIAS tiene activado el modo automático (send_events=true); cambia a manual.")

    return {
        "matias_connected": has_connection,
        "client_linked": has_client_uuid,
        "plan_ok": plan_ok,
        "has_reception_person": has_person,
        "has_mailbox": has_mailbox,
        "has_event_numbering": has_numbering,
        "remote_mode_mismatch": remote_mode_mismatch,
        "ready_for_reception": len(missing_reception) == 0,
        "ready_for_events": len(missing_events) == 0,
        "missing_for_reception": missing_reception,
        "missing_for_events": missing_events,
        "membership_summary": membership_summary,
    }
