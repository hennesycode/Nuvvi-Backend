"""Servicios de habilitación oficial DIAN, software, certificado, set de pruebas y gate comercial."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import mimetypes
from urllib.parse import urlencode
import urllib.error
import urllib.request
import uuid

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.audit.models import AuditLog
from apps.billing.models import DigitalCertificateRecord, SubscriptionModuleBalance
from apps.dian.matias_service import decrypt_secret, encrypt_secret, get_connection, is_token_expired, matias_request
from apps.dian.models import MatiasCatalogSync
from apps.invoicing.models import EmailBrandingConfig, NumberingRangeSnapshot

from .models import Company, CompanyDianProfile, CompanyProviderLink, DianHabilitationAttempt


class DianOnboardingError(Exception):
    def __init__(self, message: str, *, code: str = "dian_onboarding_error", status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


DIAN_GUIDE_STEPS = [
    {
        "step": 1,
        "title": "Ingresar como facturador electrónico en la DIAN",
        "description": "Accede al portal oficial de la DIAN (muisca.dian.gov.co / habilitación) con tu firma o credenciales de representante.",
    },
    {
        "step": 2,
        "title": "Seleccionar modalidad de operación",
        "description": "Elige 'Software propio' (o la modalidad contratada). No registres a NUVVI como Proveedor Tecnológico si operas bajo software propio.",
    },
    {
        "step": 3,
        "title": "Registrar Software y obtener ID, PIN y TestSetId",
        "description": "En 'Participantes > Facturador > Configurar modos de operación', copia el Software ID, define tu PIN de 5 dígitos y copia el TestSetId asignado.",
    },
    {
        "step": 4,
        "title": "Cargar certificado digital e iniciar set en NUVVI",
        "description": "Sube tu archivo .p12/.pfx vigente aquí en NUVVI, guarda el Software DIAN y presiona 'Iniciar pruebas DIAN' para ejecutar el set automático.",
    },
    {
        "step": 5,
        "title": "Asociar prefijos y solicitar numeración en producción",
        "description": "Tras completar la habilitación, solicita tu resolución de facturación en la DIAN, asocia el prefijo al software y sincroniza resoluciones en NUVVI.",
    },
]


def _audit(actor, company: Company, action: str, target_id: str, details: dict):
    AuditLog.objects.create(
        actor=actor,
        tenant=company.tenant,
        action=action,
        entity="company_dian_profile",
        status=AuditLog.STATUS_SUCCESS,
        message=f"{company.nit}:{target_id}"[:255],
        metadata=details,
    )


def get_or_create_dian_profile(company: Company) -> CompanyDianProfile:
    default_env = (
        CompanyDianProfile.DIAN_ENV_HABILITACION
        if company.environment == "production"
        else CompanyDianProfile.DIAN_ENV_SANDBOX
    )
    profile, _ = CompanyDianProfile.objects.get_or_create(
        company=company,
        defaults={"dian_environment": default_env},
    )
    return profile


def _connection_and_link(company: Company):
    connection = get_connection(company.environment)
    link = CompanyProviderLink.objects.filter(company=company, provider="MATIAS", environment=company.environment).first()
    return connection, link


def _missing_company_fields(company: Company) -> list[str]:
    missing = []
    checks = [
        ("legal_name", "Razón social"),
        ("nit", "NIT / identificación"),
        ("verification_digit", "Dígito de verificación"),
        ("organization_type_id", "Tipo de organización"),
        ("fiscal_regime_id", "Responsabilidad fiscal"),
        ("accounting_regime_id", "Régimen tributario"),
        ("address", "Dirección"),
        ("city_id", "Municipio / ciudad"),
        ("email", "Correo electrónico"),
    ]
    for field, label in checks:
        val = getattr(company, field, None)
        if val is None or str(val).strip() == "":
            missing.append(label)
    return missing


def _certificate_summary(company: Company, profile: CompanyDianProfile) -> dict:
    cert = (
        DigitalCertificateRecord.objects.filter(company=company, is_current=True)
        .order_by("-updated_at")
        .first()
    )
    now = timezone.now()
    expires_at = profile.certificate_expires_at or (cert.expires_at if cert else None)
    days_remaining = profile.certificate_days_remaining
    if expires_at:
        days_remaining = (expires_at - now).days

    if not expires_at and profile.certificate_status == CompanyDianProfile.CERT_MISSING and not cert:
        status = CompanyDianProfile.CERT_MISSING
    elif days_remaining is not None and days_remaining < 0:
        status = CompanyDianProfile.CERT_EXPIRED
    elif days_remaining is not None and days_remaining <= 30:
        status = CompanyDianProfile.CERT_EXPIRING_SOON
    elif profile.certificate_status in (CompanyDianProfile.CERT_ACTIVE, CompanyDianProfile.CERT_EXPIRING_SOON) or (
        cert and cert.status == DigitalCertificateRecord.Status.VALID
    ):
        status = CompanyDianProfile.CERT_ACTIVE
    else:
        status = CompanyDianProfile.CERT_MISSING

    return {
        "status": status,
        "expires_at": expires_at.isoformat() if expires_at else None,
        "days_remaining": days_remaining,
        "is_test": bool(profile.certificate_is_test or company.environment != "production"),
        "subject": cert.nit_snapshot if cert else "",
        "issuer": cert.issuer if cert else "",
    }


def _numbering_summary(company: Company) -> dict:
    snapshot = (
        NumberingRangeSnapshot.objects.filter(company=company, environment=company.environment, success=True)
        .order_by("-fetched_at")
        .first()
    )
    resolutions = (snapshot.payload or {}).get("resolutions") if snapshot and isinstance(snapshot.payload, dict) else []
    today = timezone.localdate().isoformat()
    active_fe = []
    nc_seqs = []
    nd_seqs = []
    for item in resolutions or []:
        doc_type = int(item.get("type_document_id") or 0)
        is_active = bool(item.get("active", True))
        date_up = str(item.get("date_up") or "")
        not_expired = not date_up or date_up >= today
        if doc_type in (1, 7) and is_active and not_expired and str(item.get("resolution_number") or "").strip():
            active_fe.append(item)
        elif doc_type == 5 and is_active:
            nc_seqs.append(item)
        elif doc_type == 4 and is_active:
            nd_seqs.append(item)

    return {
        "synced": bool(snapshot),
        "fetched_at": snapshot.fetched_at.isoformat() if snapshot else None,
        "active_invoice_count": len(active_fe),
        "active_invoice_resolutions": active_fe,
        "has_nc_sequence": bool(nc_seqs),
        "has_nd_sequence": bool(nd_seqs),
    }


def _quota_summary(company: Company) -> dict:
    bal = (
        SubscriptionModuleBalance.objects.filter(
            company=company,
            module=SubscriptionModuleBalance.Module.INVOICING,
            status=SubscriptionModuleBalance.Status.ACTIVE,
        )
        .order_by("-updated_at")
        .first()
    )
    if not bal:
        return {"has_balance": False, "quota": 0, "consumed": 0, "committed": 0, "available": 0}
    avail = max(bal.quota - bal.consumed_documents - bal.committed_documents, 0)
    return {
        "has_balance": True,
        "quota": bal.quota,
        "consumed": bal.consumed_documents,
        "committed": bal.committed_documents,
        "available": avail,
    }


def _serialize_profile(profile: CompanyDianProfile) -> dict:
    return {
        "id": str(profile.id),
        "onboarding_stage": profile.onboarding_stage,
        "dian_environment": profile.dian_environment,
        "software_id": profile.software_id,
        "software_identification": profile.software_identification,
        "has_pin": bool(profile.software_pin_encrypted),
        "testset_id": profile.testset_id,
        "technical_key": profile.technical_key,
        "integration_type": profile.integration_type,
        "software_type_id": profile.software_type_id,
        "software_environment_id": profile.software_environment_id,
        "certificate_id": profile.certificate_id,
        "certificate_status": profile.certificate_status,
        "active_test_process_id": profile.active_test_process_id,
        "last_test_status": profile.last_test_status,
        "last_test_summary": profile.last_test_summary or {},
        "habilitated_at": profile.habilitated_at.isoformat() if profile.habilitated_at else None,
        "commercial_production_authorized": profile.commercial_production_authorized,
        "commercial_authorized_at": profile.commercial_authorized_at.isoformat() if profile.commercial_authorized_at else None,
        "last_synced_at": profile.last_synced_at.isoformat() if profile.last_synced_at else None,
        "last_error": profile.last_error,
    }


def evaluate_company_readiness(company: Company) -> dict:
    """Evalúa en tiempo real los 8 pasos de habilitación y los 12 requisitos del gate comercial."""
    profile = get_or_create_dian_profile(company)
    connection, link = _connection_and_link(company)

    missing_fields = _missing_company_fields(company)
    step1_ok = len(missing_fields) == 0

    matias_conn_ok = bool(
        connection and connection.enabled and connection.base_url and connection.encrypted_access_token and not is_token_expired(connection)
    )
    matias_link_ok = bool(
        link and link.provider_status == CompanyProviderLink.STATUS_REGISTERED and link.matias_client_uuid and link.enabled_in_provider
    )
    step2_ok = matias_conn_ok and matias_link_ok

    cert = _certificate_summary(company, profile)
    step3_ok = cert["status"] in (CompanyDianProfile.CERT_ACTIVE, CompanyDianProfile.CERT_EXPIRING_SOON) and (
        company.environment != "production" or not cert["is_test"]
    )

    step4_ok = bool(profile.software_id and profile.software_identification and profile.testset_id)

    last_attempt = DianHabilitationAttempt.objects.filter(company=company, environment=company.environment).first()
    test_started = bool(profile.active_test_process_id or last_attempt)
    test_running = profile.onboarding_stage == CompanyDianProfile.STAGE_TESTING or (
        last_attempt is not None and last_attempt.status in (DianHabilitationAttempt.STATUS_INITIATED, DianHabilitationAttempt.STATUS_RUNNING)
    )
    step5_ok = test_started

    habilitated = profile.onboarding_stage == CompanyDianProfile.STAGE_HABILITATED and bool(profile.habilitated_at)
    step6_ok = habilitated

    numbering = _numbering_summary(company)
    step7_ok = numbering["active_invoice_count"] > 0

    quota = _quota_summary(company)
    catalogs_ok = MatiasCatalogSync.objects.filter(connection__environment=company.environment).exists()
    company_active = company.local_status == Company.LOCAL_ACTIVE
    delivery_ok = bool(getattr(settings, "EMAIL_DELIVERY_PROVIDER", "") or EmailBrandingConfig.objects.filter(company=company).exists())
    no_blocking_errors = not bool(profile.last_error) and profile.onboarding_stage not in (
        CompanyDianProfile.STAGE_FAILED,
        CompanyDianProfile.STAGE_UNCERTAIN,
    )

    technical_ready = all(
        [
            company_active,
            quota["has_balance"] and quota["available"] > 0,
            step1_ok,
            step2_ok,
            step3_ok,
            step4_ok,
            step6_ok,
            step7_ok,
            catalogs_ok,
            delivery_ok,
            no_blocking_errors,
        ]
    )
    production_ready = bool(technical_ready and profile.commercial_production_authorized)

    missing_requirements: list[str] = []
    if not company_active:
        missing_requirements.append("La empresa no está activa en NUVVI.")
    if not step1_ok:
        missing_requirements.append(f"Faltan datos fiscales de la empresa: {', '.join(missing_fields)}.")
    if not step2_ok:
        missing_requirements.append("Falta vincular y autorizar la subcuenta en MATIAS.")
    if not step3_ok:
        missing_requirements.append("Falta un certificado digital vigente válido para el ambiente.")
    if not step4_ok:
        missing_requirements.append("Falta configurar el Software DIAN (Software ID, identificación y TestSetId).")
    if not step6_ok:
        missing_requirements.append("La habilitación DIAN aún no ha finalizado exitosamente.")
    if not step7_ok:
        missing_requirements.append("Falta sincronizar una resolución de facturación electrónica vigente.")
    if not (quota["has_balance"] and quota["available"] > 0):
        missing_requirements.append("La empresa no tiene suscripción activa o cupo documental disponible.")
    if not catalogs_ok:
        missing_requirements.append("Falta sincronizar los catálogos fiscales MATIAS del ambiente.")
    if not no_blocking_errors:
        missing_requirements.append(f"Existe un bloqueo técnico pendiente: {profile.last_error or profile.onboarding_stage}.")
    if technical_ready and not profile.commercial_production_authorized:
        missing_requirements.append("Falta la autorización administrativa final para activar producción.")

    steps = [
        {
            "key": "company_info",
            "number": 1,
            "title": "Información empresarial",
            "status": "done" if step1_ok else "current",
            "detail": "Datos fiscales completos" if step1_ok else f"Faltan: {', '.join(missing_fields[:3])}",
        },
        {
            "key": "matias_link",
            "number": 2,
            "title": "Vinculación con MATIAS",
            "status": "done" if step2_ok else ("current" if step1_ok else "pending"),
            "detail": f"Subcuenta {link.matias_client_uuid[:8]}…" if step2_ok and link else "Subcuenta pendiente",
        },
        {
            "key": "certificate",
            "number": 3,
            "title": "Certificado digital",
            "status": "done" if step3_ok else ("error" if cert["status"] == "expired" else ("current" if step2_ok else "pending")),
            "detail": (
                f"Vigente ({cert['days_remaining']} días restantes)"
                if step3_ok and cert["days_remaining"] is not None
                else ("Certificado vencido" if cert["status"] == "expired" else "Pendiente de carga")
            ),
        },
        {
            "key": "software_dian",
            "number": 4,
            "title": "Software DIAN",
            "status": "done" if step4_ok else ("current" if step3_ok else "pending"),
            "detail": f"Software #{profile.software_id}" if step4_ok else "Configurar ID, PIN y TestSetId",
        },
        {
            "key": "test_set",
            "number": 5,
            "title": "Set de pruebas DIAN",
            "status": "done" if step6_ok else ("current" if (step4_ok and (test_running or not test_started)) else "pending"),
            "detail": "Set en ejecución" if test_running else ("Set iniciado" if step5_ok else "Listo para iniciar en MATIAS"),
        },
        {
            "key": "habilitation_result",
            "number": 6,
            "title": "Confirmación de habilitación",
            "status": "done" if step6_ok else ("error" if profile.onboarding_stage in ("failed", "requires_attention") else ("current" if test_started else "pending")),
            "detail": "Habilitada ante DIAN" if step6_ok else (profile.last_error or "Pendiente de confirmación"),
        },
        {
            "key": "numbering",
            "number": 7,
            "title": "Resolución y numeración",
            "status": "done" if step7_ok else ("current" if step6_ok else "pending"),
            "detail": f"{numbering['active_invoice_count']} resolución(es) FE activa(s)" if step7_ok else "Sincronizar resoluciones DIAN",
        },
        {
            "key": "commercial_activation",
            "number": 8,
            "title": "Activación comercial",
            "status": "done" if production_ready else ("current" if technical_ready else "pending"),
            "detail": "Operativa en producción" if production_ready else ("Lista para autorización administrativa" if technical_ready else "Requiere completar pasos previos"),
        },
    ]

    done_count = sum(1 for s in steps if s["status"] == "done")
    return {
        "company_id": str(company.id),
        "company_name": company.legal_name,
        "nit": company.nit,
        "environment": company.environment,
        "progress_done": done_count,
        "progress_total": 8,
        "technical_ready": technical_ready,
        "production_ready": production_ready,
        "missing_fields": missing_fields,
        "missing_requirements": missing_requirements,
        "certificate": cert,
        "numbering": numbering,
        "quota": quota,
        "matias_connected": matias_conn_ok,
        "matias_linked": matias_link_ok,
        "profile": _serialize_profile(profile),
        "steps": steps,
        "guide": DIAN_GUIDE_STEPS,
    }


def _extract_matias_list(data: dict) -> list[dict]:
    if not isinstance(data, dict):
        return []
    dr = data.get("dataRecord") or data.get("dataRecords") or data.get("data") or {}
    if isinstance(dr, dict):
        rows = dr.get("data") or []
        if isinstance(rows, list):
            return [r for r in rows if isinstance(r, dict)]
        if dr.get("id") or dr.get("identification"):
            return [dr]
    if isinstance(dr, list):
        return [r for r in dr if isinstance(r, dict)]
    return []


def sync_dian_status(company: Company, actor=None) -> dict:
    """Consulta MATIAS (/certificate, /software, /software/test/{id}, /resolutions) y actualiza CompanyDianProfile."""
    profile = get_or_create_dian_profile(company)
    connection, link = _connection_and_link(company)
    if not connection or not connection.enabled or not link or not link.matias_client_uuid:
        raise DianOnboardingError("La empresa no tiene conexión o subcuenta MATIAS activa.", code="matias_unlinked", status_code=400)

    token = decrypt_secret(connection.encrypted_access_token)
    q = urlencode({"client_uuid": link.matias_client_uuid})

    # 1. Certificado digital
    cert_resp = matias_request(connection, f"/certificate/expiration/{company.nit}?{q}", method="GET", token=token, timeout=15)
    cert_data = cert_resp.get("data") if isinstance(cert_resp.get("data"), dict) else {}
    if cert_resp.get("ok") and cert_data:
        exp_raw = cert_data.get("expires_at")
        parsed_exp = parse_datetime(str(exp_raw)) if exp_raw else None
        if parsed_exp and timezone.is_naive(parsed_exp):
            parsed_exp = timezone.make_aware(parsed_exp)
        days_rem = cert_data.get("days_remaining")
        if parsed_exp:
            profile.certificate_expires_at = parsed_exp
        if isinstance(days_rem, int):
            profile.certificate_days_remaining = days_rem
            profile.certificate_status = (
                CompanyDianProfile.CERT_EXPIRED if days_rem < 0
                else (CompanyDianProfile.CERT_EXPIRING_SOON if days_rem <= 30 else CompanyDianProfile.CERT_ACTIVE)
            )
        profile.certificate_is_test = company.environment != "production"
    else:
        cert_list = _extract_matias_list(matias_request(connection, f"/certificate?{q}", method="GET", token=token, timeout=15).get("data") or {})
        if cert_list:
            first = cert_list[0]
            profile.certificate_id = str(first.get("id") or profile.certificate_id)
            profile.certificate_status = CompanyDianProfile.CERT_ACTIVE

    # 2. Software DIAN
    sw_resp = matias_request(connection, f"/software?{q}", method="GET", token=token, timeout=15)
    sw_rows = _extract_matias_list(sw_resp.get("data") or {})
    if sw_rows:
        fe_sw = next((r for r in sw_rows if int(r.get("type_id") or 1) == 1), sw_rows[0])
        profile.software_id = str(fe_sw.get("id") or profile.software_id)
        profile.software_identification = str(fe_sw.get("identification") or profile.software_identification)
        profile.testset_id = str(fe_sw.get("testsetid") or profile.testset_id)
        if fe_sw.get("environment_id"):
            profile.software_environment_id = int(fe_sw["environment_id"])
            if company.environment == "production":
                profile.dian_environment = (
                    CompanyDianProfile.DIAN_ENV_PRODUCCION if profile.software_environment_id == 1 else CompanyDianProfile.DIAN_ENV_HABILITACION
                )

    profile.last_synced_at = timezone.now()
    profile.last_error = ""
    if profile.onboarding_stage == CompanyDianProfile.STAGE_PENDING_CONFIG and profile.software_id:
        profile.onboarding_stage = (
            CompanyDianProfile.STAGE_READY_FOR_TEST if profile.testset_id else CompanyDianProfile.STAGE_CONFIGURED
        )
    profile.save()

    # 3. Estado del set si hay software_id y está en pruebas
    if profile.software_id and profile.onboarding_stage == CompanyDianProfile.STAGE_TESTING:
        poll_dian_habilitation(company, actor=actor)

    # 4. Resoluciones
    try:
        from apps.invoicing.fiscal import sync_resolutions

        sync_resolutions(company)
    except Exception:
        pass

    _audit(actor, company, "dian.sync_status", profile.id, {"environment": company.environment, "software_id": profile.software_id})
    return evaluate_company_readiness(company)


def save_dian_software(company: Company, data: dict, actor=None) -> dict:
    """Registra o actualiza el software DIAN en MATIAS (POST /software o PUT /software/{id} usando records JSON)."""
    profile = get_or_create_dian_profile(company)
    connection, link = _connection_and_link(company)
    if not connection or not connection.enabled or not link or not link.matias_client_uuid:
        raise DianOnboardingError("La empresa debe tener subcuenta MATIAS activa antes de configurar software.", status_code=400)

    identification = str(data.get("identification") or profile.software_identification).strip()
    pin = str(data.get("pin") or "").strip()
    testsetid = str(data.get("testsetid") or profile.testset_id).strip()
    technical_key = str(data.get("technical_key") or profile.technical_key).strip()
    env_id = int(data.get("environment_id") or profile.software_environment_id or 2)
    type_id = int(data.get("type_id") or 1)
    integration_type = str(data.get("integration_type") or profile.integration_type or "software_propio").strip()

    if not identification:
        raise DianOnboardingError("El Software ID (identification) de la DIAN es obligatorio.", status_code=400)
    if not pin and not profile.software_pin_encrypted:
        raise DianOnboardingError("El PIN del software DIAN es obligatorio.", status_code=400)
    effective_pin = pin or decrypt_secret(profile.software_pin_encrypted)

    record_payload = {
        "identification": identification,
        "pin": effective_pin,
        "type_id": type_id,
        "environment_id": env_id,
    }
    if testsetid:
        record_payload["testsetid"] = testsetid
    if technical_key:
        record_payload["technical_key"] = technical_key

    token = decrypt_secret(connection.encrypted_access_token)
    q = urlencode({"client_uuid": link.matias_client_uuid})
    body = {"records": json.dumps(record_payload)}
    if profile.software_id:
        resp = matias_request(connection, f"/software/{profile.software_id}?{q}", method="PUT", token=token, payload=body, timeout=20)
    else:
        resp = matias_request(connection, f"/software?{q}", method="POST", token=token, payload=body, timeout=20)

    if not resp.get("ok"):
        err = resp.get("error") or (resp.get("data") or {}).get("message") or "No se pudo guardar el software DIAN en MATIAS."
        profile.last_error = str(err)[:500]
        profile.save(update_fields=["last_error", "updated_at"])
        raise DianOnboardingError(str(err), code="matias_software_error", status_code=422)

    resp_rows = _extract_matias_list(resp.get("data") or {})
    if resp_rows and resp_rows[0].get("id"):
        profile.software_id = str(resp_rows[0]["id"])
    elif isinstance(resp.get("data"), dict) and resp["data"].get("id"):
        profile.software_id = str(resp["data"]["id"])

    profile.software_identification = identification
    if pin:
        profile.software_pin_encrypted = encrypt_secret(pin)
    profile.testset_id = testsetid
    profile.technical_key = technical_key
    profile.integration_type = integration_type
    profile.software_type_id = type_id
    profile.software_environment_id = env_id
    profile.last_error = ""
    profile.onboarding_stage = (
        CompanyDianProfile.STAGE_READY_FOR_TEST if (profile.software_id and testsetid) else CompanyDianProfile.STAGE_CONFIGURED
    )
    profile.save()

    _audit(actor, company, "dian.software_saved", profile.id, {"software_id": profile.software_id, "environment_id": env_id})
    return evaluate_company_readiness(company)


def upload_dian_certificate(company: Company, file_obj, password: str, description: str = "", actor=None) -> dict:
    """Carga certificado .p12/.pfx en MATIAS sin almacenar la contraseña en texto plano."""
    profile = get_or_create_dian_profile(company)
    connection, link = _connection_and_link(company)
    if not connection or not connection.enabled or not link or not link.matias_client_uuid:
        raise DianOnboardingError("La empresa debe tener subcuenta MATIAS activa para cargar certificado.", status_code=400)
    if not file_obj or not password:
        raise DianOnboardingError("Debes adjuntar el archivo .p12/.pfx y su contraseña.", status_code=400)

    token = decrypt_secret(connection.encrypted_access_token)
    q = urlencode({"client_uuid": link.matias_client_uuid})
    url = f"{connection.base_url.rstrip('/')}/certificate?{q}"
    boundary = f"----NuvviCert{uuid.uuid4().hex}"
    filename = getattr(file_obj, "name", "certificate.p12")
    raw_bytes = file_obj.read()
    ctype = mimetypes.guess_type(filename)[0] or "application/x-pkcs12"

    parts = []
    for name, val in (("password", password), ("description", description or f"Certificado {company.legal_name}")):
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{val}\r\n".encode("utf-8"))
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"certificate\"; filename=\"{filename}\"\r\nContent-Type: {ctype}\r\n\r\n".encode("utf-8")
        + raw_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp_data = json.loads(resp.read().decode("utf-8", "ignore") or "{}")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", "ignore")
        raise DianOnboardingError(f"Error al cargar certificado en MATIAS (HTTP {exc.code}): {err_body[:250]}", status_code=422)
    except Exception as exc:
        raise DianOnboardingError(f"Error de comunicación al cargar certificado: {exc}", status_code=502)

    DigitalCertificateRecord.objects.filter(nit_snapshot=company.nit, is_current=True).update(is_current=False)
    DigitalCertificateRecord.objects.create(
        tenant=company.tenant,
        company=company,
        nit_snapshot=company.nit,
        issuer="MATIAS Upload",
        is_current=True,
        status=DigitalCertificateRecord.Status.VALID,
        expires_at=timezone.now() + timedelta(days=365),
    )
    profile.certificate_id = str((resp_data.get("data") or {}).get("id") or profile.certificate_id)
    profile.certificate_status = CompanyDianProfile.CERT_ACTIVE
    profile.certificate_is_test = company.environment != "production"
    profile.last_error = ""
    profile.save(update_fields=["certificate_id", "certificate_status", "certificate_is_test", "last_error", "updated_at"])

    _audit(actor, company, "dian.certificate_uploaded", profile.id, {"filename": filename, "environment": company.environment})
    return sync_dian_status(company, actor=actor)


def start_dian_habilitation(company: Company, actor=None, *, confirm: bool = False) -> dict:
    """Inicia el set automático de pruebas DIAN en MATIAS (POST /document/run-test)."""
    if not confirm:
        raise DianOnboardingError("Se requiere confirmación explícita para iniciar el set de pruebas DIAN.", status_code=400)

    readiness = evaluate_company_readiness(company)
    profile = get_or_create_dian_profile(company)
    if profile.onboarding_stage in (CompanyDianProfile.STAGE_TESTING, CompanyDianProfile.STAGE_UNCERTAIN):
        raise DianOnboardingError(
            "Ya existe un proceso de habilitación activo o incierto; consulta su estado antes de iniciar otro.",
            code="habilitation_already_running",
            status_code=409,
        )
    if not readiness["matias_linked"]:
        raise DianOnboardingError("La empresa no está vinculada en MATIAS.", status_code=400)
    if not profile.software_id or not profile.testset_id:
        raise DianOnboardingError("Configura primero el Software ID de MATIAS y el TestSetId de la DIAN.", status_code=400)
    if not str(profile.software_id).isdigit():
        raise DianOnboardingError("El identificador numérico de software (software_id) en MATIAS es inválido.", status_code=400)
    if profile.certificate_status == CompanyDianProfile.CERT_EXPIRED or readiness["certificate"]["status"] == CompanyDianProfile.CERT_MISSING:
        raise DianOnboardingError("El certificado digital no existe o está vencido.", status_code=400)

    connection, link = _connection_and_link(company)
    token = decrypt_secret(connection.encrypted_access_token)
    q = urlencode({"client_uuid": link.matias_client_uuid})

    with transaction.atomic():
        locked = CompanyDianProfile.objects.select_for_update().get(pk=profile.pk)
        if locked.onboarding_stage in (CompanyDianProfile.STAGE_TESTING, CompanyDianProfile.STAGE_UNCERTAIN):
            raise DianOnboardingError("Proceso de habilitación ya en curso.", code="habilitation_already_running", status_code=409)
        attempt = DianHabilitationAttempt.objects.create(
            company=company,
            environment=company.environment,
            software_id=locked.software_id,
            testset_id=locked.testset_id,
            status=DianHabilitationAttempt.STATUS_INITIATED,
            initiated_by=actor,
        )
        locked.onboarding_stage = CompanyDianProfile.STAGE_TESTING
        locked.last_test_status = "running"
        locked.last_error = ""
        locked.save(update_fields=["onboarding_stage", "last_test_status", "last_error", "updated_at"])

    resp = matias_request(
        connection,
        f"/document/run-test?{q}",
        method="POST",
        token=token,
        payload={"software_id": int(profile.software_id)},
        timeout=30,
    )
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}

    if resp.get("ok"):
        proc_id = str(data.get("process_id") or data.get("id") or data.get("trackId") or attempt.id)
        attempt.provider_process_id = proc_id
        attempt.status = DianHabilitationAttempt.STATUS_RUNNING
        attempt.response_summary = data
        attempt.save(update_fields=["provider_process_id", "status", "response_summary", "updated_at"])
        profile.active_test_process_id = proc_id
        profile.last_test_status = "running"
        profile.save(update_fields=["active_test_process_id", "last_test_status", "updated_at"])
    elif resp.get("status_code") in (0, 409, 500, 502, 503, 504):
        err = resp.get("error") or "Respuesta incierta al iniciar habilitación."
        attempt.status = DianHabilitationAttempt.STATUS_UNCERTAIN
        attempt.error_message = str(err)[:500]
        attempt.save(update_fields=["status", "error_message", "updated_at"])
        profile.onboarding_stage = CompanyDianProfile.STAGE_UNCERTAIN
        profile.last_test_status = "uncertain"
        profile.last_error = str(err)[:500]
        profile.save(update_fields=["onboarding_stage", "last_test_status", "last_error", "updated_at"])
    else:
        err = resp.get("error") or data.get("message") or "MATIAS rechazó el inicio del set de pruebas."
        attempt.status = DianHabilitationAttempt.STATUS_FAILED
        attempt.error_message = str(err)[:500]
        attempt.response_summary = data
        attempt.finished_at = timezone.now()
        attempt.save(update_fields=["status", "error_message", "response_summary", "finished_at", "updated_at"])
        profile.onboarding_stage = CompanyDianProfile.STAGE_FAILED
        profile.last_test_status = "failed"
        profile.last_error = str(err)[:500]
        profile.save(update_fields=["onboarding_stage", "last_test_status", "last_error", "updated_at"])
        raise DianOnboardingError(str(err), code="run_test_rejected", status_code=422)

    _audit(actor, company, "dian.habilitation_started", profile.id, {"software_id": profile.software_id, "attempt_id": str(attempt.id)})
    return evaluate_company_readiness(company)


def poll_dian_habilitation(company: Company, actor=None) -> dict:
    """Consulta GET /software/test/{software_id} y GET /software/{software_id} sin asumir éxito sin verificar."""
    profile = get_or_create_dian_profile(company)
    connection, link = _connection_and_link(company)
    if not connection or not connection.enabled or not link or not link.matias_client_uuid or not profile.software_id:
        return evaluate_company_readiness(company)

    token = decrypt_secret(connection.encrypted_access_token)
    q = urlencode({"client_uuid": link.matias_client_uuid})

    test_resp = matias_request(connection, f"/software/test/{profile.software_id}?{q}", method="GET", token=token, timeout=20)
    sw_resp = matias_request(connection, f"/software/{profile.software_id}?{q}", method="GET", token=token, timeout=20)

    test_data = test_resp.get("data") if isinstance(test_resp.get("data"), dict) else {}
    sw_data = sw_resp.get("data") if isinstance(sw_resp.get("data"), dict) else {}
    sw_rows = _extract_matias_list(sw_data)
    sw_obj = sw_rows[0] if sw_rows else sw_data

    raw_status = str(test_data.get("status") or (test_data.get("data") or {}).get("status") or "").upper()
    summary = {
        "raw_status": raw_status or "UNKNOWN",
        "required": test_data.get("required_documents") or test_data.get("required") or {},
        "sent": test_data.get("sent_documents") or test_data.get("sent") or 0,
        "accepted": test_data.get("accepted_documents") or test_data.get("accepted") or 0,
        "rejected": test_data.get("rejected_documents") or test_data.get("rejected") or 0,
        "errors": test_data.get("errors") or [],
        "software_environment_id": sw_obj.get("environment_id"),
    }
    profile.last_test_summary = summary
    if sw_obj.get("environment_id"):
        profile.software_environment_id = int(sw_obj["environment_id"])

    attempt = DianHabilitationAttempt.objects.filter(company=company, environment=company.environment).first()
    if raw_status in ("FINISHED", "COMPLETED", "APPROVED", "HABILITATED"):
        has_errors = bool(summary["errors"]) or (isinstance(summary["rejected"], int) and summary["rejected"] > 0 and not summary["accepted"])
        if has_errors:
            profile.onboarding_stage = CompanyDianProfile.STAGE_REQUIRES_ATTENTION
            profile.last_test_status = "failed"
            profile.last_error = "El set finalizó con documentos rechazados o errores DIAN."
        else:
            profile.onboarding_stage = CompanyDianProfile.STAGE_HABILITATED
            profile.last_test_status = "finished"
            profile.habilitated_at = profile.habilitated_at or timezone.now()
            profile.last_error = ""
            if company.environment == "production":
                profile.dian_environment = (
                    CompanyDianProfile.DIAN_ENV_PRODUCCION if profile.software_environment_id == 1 else CompanyDianProfile.DIAN_ENV_HABILITACION
                )
        if attempt:
            attempt.status = DianHabilitationAttempt.STATUS_FAILED if has_errors else DianHabilitationAttempt.STATUS_FINISHED
            attempt.resulting_environment_id = profile.software_environment_id
            attempt.documents_summary = summary
            attempt.finished_at = timezone.now()
            attempt.save(update_fields=["status", "resulting_environment_id", "documents_summary", "finished_at", "updated_at"])
    elif raw_status in ("FAILED", "ERROR", "REJECTED"):
        profile.onboarding_stage = CompanyDianProfile.STAGE_FAILED
        profile.last_test_status = "failed"
        profile.last_error = str(test_data.get("message") or "Habilitación DIAN fallida.")[:500]
        if attempt:
            attempt.status = DianHabilitationAttempt.STATUS_FAILED
            attempt.error_message = profile.last_error
            attempt.documents_summary = summary
            attempt.finished_at = timezone.now()
            attempt.save(update_fields=["status", "error_message", "documents_summary", "finished_at", "updated_at"])

    profile.last_synced_at = timezone.now()
    profile.save()
    _audit(actor, company, "dian.habilitation_polled", profile.id, {"raw_status": raw_status, "stage": profile.onboarding_stage})
    return evaluate_company_readiness(company)


def authorize_commercial_production(company: Company, actor, *, authorize: bool) -> dict:
    """Autoriza o revoca la activación comercial en producción tras validar todos los requisitos técnicos."""
    profile = get_or_create_dian_profile(company)
    if authorize:
        readiness = evaluate_company_readiness(company)
        if not readiness["technical_ready"]:
            raise DianOnboardingError(
                "No se puede activar producción comercial porque faltan requisitos obligatorios: "
                + " ".join(readiness["missing_requirements"]),
                code="production_gate_blocked",
                status_code=400,
            )
        profile.commercial_production_authorized = True
        profile.commercial_authorized_by = actor
        profile.commercial_authorized_at = timezone.now()
        profile.dian_environment = CompanyDianProfile.DIAN_ENV_PRODUCCION
    else:
        profile.commercial_production_authorized = False
        profile.commercial_authorized_by = None
        profile.commercial_authorized_at = None
    profile.save(
        update_fields=[
            "commercial_production_authorized",
            "commercial_authorized_by",
            "commercial_authorized_at",
            "dian_environment",
            "updated_at",
        ]
    )
    _audit(actor, company, "dian.commercial_authorization", profile.id, {"authorized": authorize})
    return evaluate_company_readiness(company)
