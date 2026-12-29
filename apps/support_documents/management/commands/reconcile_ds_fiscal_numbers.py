from __future__ import annotations

import base64
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.companies.models import Company
from apps.support_documents.models import SupportAdjustmentNote, SupportDocument
from apps.support_documents.services.documents import read_support_file_bytes
from apps.support_documents.services.emission import (
    build_real_cuds_key,
    build_real_folio_key,
    extract_authentic_ds_folio,
    extract_xml_billing_reference,
    extract_xml_cbc_id,
    is_support_record_simulated,
    split_fiscal_folio,
)


def _get_local_xml_bytes(obj) -> bytes | None:
    """Obtiene los bytes XML almacenados localmente o desde el último intento aceptado."""
    xml_file = obj.files.filter(file_type="XML").order_by("-created_at").first()
    if xml_file is not None:
        try:
            data = read_support_file_bytes(xml_file)
            if data:
                return data
        except Exception:
            pass
    accepted_attempt = (
        obj.attempts.filter(status="accepted", simulated=False)
        .order_by("-attempt_number", "-created_at")
        .first()
    )
    if accepted_attempt and isinstance(accepted_attempt.response_payload, dict):
        xml_b64 = accepted_attempt.response_payload.get("XmlBase64Bytes")
        if xml_b64:
            try:
                return base64.b64decode(xml_b64)
            except Exception:
                pass
    return None


def _resolve_local_authentic_folio(obj, default_prefix: str) -> dict[str, str]:
    """Lee el folio fiscal auténtico desde XML almacenado o intento aceptado (sin emitir ni alterar)."""
    xml_bytes = _get_local_xml_bytes(obj)
    xml_id = extract_xml_cbc_id(xml_bytes)
    if xml_id:
        pref, num, full = split_fiscal_folio(xml_id, default_prefix)
        return {"fiscal_number": full, "prefix": pref, "document_number": num, "source": "stored_xml"}

    accepted_attempt = (
        obj.attempts.filter(status="accepted", simulated=False)
        .order_by("-attempt_number", "-created_at")
        .first()
    )
    if accepted_attempt and isinstance(accepted_attempt.response_payload, dict):
        info = extract_authentic_ds_folio(accepted_attempt.response_payload, default_prefix=default_prefix)
        if info["fiscal_number"]:
            return info

    return {"fiscal_number": "", "prefix": (obj.prefix or default_prefix).strip(), "document_number": "", "source": "missing"}


def _fetch_remote_authentic_folio(obj, default_prefix: str) -> dict[str, str]:
    """Consulta solo-lectura en MATIAS (GET /documents o /status/document) sin reemitir."""
    from apps.dian.fiscal_engine import query_matias_status
    from apps.dian.matias_service import decrypt_secret
    from apps.radian.services.matias_client import resolve_matias_context

    conn, link = resolve_matias_context(obj.company)
    token = decrypt_secret(conn.encrypted_access_token)
    lookup_uuid = obj.remote_uuid or str(obj.document_uuid)
    q_res = query_matias_status(
        conn,
        token=token,
        client_uuid=(link.matias_client_uuid if link else "") or "",
        lookup_uuid=lookup_uuid,
        track_id=obj.cuds if obj.cuds else "",
    )
    extracted = q_res.get("extracted") or {}
    data = extracted.get("raw") or extracted.get("primary") or {}
    return extract_authentic_ds_folio(data, default_prefix=default_prefix)


class Command(BaseCommand):
    help = (
        "Concilia metadatos de folio fiscal (prefix/document_number/fiscal_number) en DS y NAS "
        "comparando contra el XML auténtico / respuesta MATIAS sin modificar XML, CUDS, historial ni cupo."
    )

    def add_arguments(self, parser):
        parser.add_argument("--company-id", type=str, default="", help="Filtra por ID de empresa.")
        parser.add_argument("--nit", type=str, default="", help="Filtra por NIT de empresa.")
        parser.add_argument(
            "--environment",
            type=str,
            default="sandbox",
            choices=["sandbox", "production"],
            help="Ambiente objetivo (por defecto: sandbox).",
        )
        parser.add_argument(
            "--fetch-remote",
            action="store_true",
            help="Consulta solo-lectura en el proveedor cuando no exista XML o folio local.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Aplica los cambios respaldados en JSON. Sin esta bandera se ejecuta en modo --dry-run.",
        )
        parser.add_argument(
            "--backup-path",
            type=str,
            default="",
            help="Ruta del archivo JSON de respaldo antes de aplicar cambios.",
        )

    def handle(self, *args, **options):
        environment = options["environment"]
        apply_changes = bool(options["apply"])
        fetch_remote = bool(options["fetch_remote"])
        company_id = str(options.get("company_id") or "").strip()
        nit = str(options.get("nit") or "").strip()

        companies = Company.objects.filter(environment=environment)
        if company_id:
            companies = companies.filter(id=company_id)
        if nit:
            companies = companies.filter(nit=nit)

        company_list = list(companies)
        if not company_list:
            raise CommandError(f"No se encontraron empresas en ambiente '{environment}' con los filtros indicados.")

        report: dict[str, Any] = {
            "mode": "apply" if apply_changes else "dry_run",
            "environment": environment,
            "generated_at": timezone.now().isoformat(),
            "companies": len(company_list),
            "summary": {
                "inspected": 0,
                "already_aligned": 0,
                "to_update": 0,
                "updated": 0,
                "simulated_flagged": 0,
                "conflicts": 0,
                "historical_discrepancies": 0,
                "missing_source": 0,
            },
            "actions": [],
            "conflicts": [],
            "discrepancies": [],
        }
        backup_rows: list[dict[str, Any]] = []
        pending_updates: list[tuple[Any, dict[str, Any]]] = []
        ds_new_folios: dict[str, str] = {}

        for company in company_list:
            for model_cls, kind, default_prefix in (
                (SupportDocument, "support_document", "DS"),
                (SupportAdjustmentNote, "adjustment_note", "NAS"),
            ):
                qs = model_cls.objects.filter(
                    company=company,
                    environment=environment,
                    status=SupportDocument.STATUS_VALIDATED,
                ).order_by("created_at", "id")

                folio_owners: dict[str, list[dict[str, Any]]] = defaultdict(list)
                cuds_owners: dict[str, list[dict[str, Any]]] = defaultdict(list)
                resolved_rows: list[dict[str, Any]] = []

                for obj in qs:
                    report["summary"]["inspected"] += 1
                    simulated = is_support_record_simulated(obj)
                    if simulated:
                        sim_updates: dict[str, Any] = {}
                        if not obj.is_simulated:
                            sim_updates["is_simulated"] = True
                        if obj.real_folio_key is not None:
                            sim_updates["real_folio_key"] = None
                        if obj.real_cuds_key is not None:
                            sim_updates["real_cuds_key"] = None
                        if sim_updates:
                            report["summary"]["simulated_flagged"] += 1
                            backup_rows.append(
                                {
                                    "kind": kind,
                                    "id": str(obj.id),
                                    "company_id": str(company.id),
                                    "environment": environment,
                                    "is_simulated": obj.is_simulated,
                                    "prefix": obj.prefix,
                                    "document_number": obj.document_number,
                                    "fiscal_number": obj.fiscal_number,
                                    "internal_reference": obj.internal_reference,
                                    "real_folio_key": obj.real_folio_key,
                                    "real_cuds_key": obj.real_cuds_key,
                                    "cuds": obj.cuds,
                                }
                            )
                            pending_updates.append((obj, sim_updates))
                            report["actions"].append(
                                {
                                    "kind": kind,
                                    "id": str(obj.id),
                                    "action": "mark_simulated",
                                    "current_fiscal_number": obj.fiscal_number,
                                    "target_fiscal_number": obj.fiscal_number,
                                    "source": "legacy_attempt_simulated",
                                }
                            )
                        continue

                    folio_info = _resolve_local_authentic_folio(obj, default_prefix)
                    if not folio_info["fiscal_number"] and fetch_remote:
                        try:
                            folio_info = _fetch_remote_authentic_folio(obj, default_prefix)
                        except Exception as exc:
                            report["conflicts"].append(
                                {
                                    "kind": kind,
                                    "id": str(obj.id),
                                    "reason": f"remote_lookup_error: {exc.__class__.__name__}",
                                    "current_fiscal_number": obj.fiscal_number,
                                }
                            )
                            continue

                    target_folio = folio_info["fiscal_number"]
                    norm_cuds = str(obj.cuds or "").strip().lower()
                    if not target_folio:
                        report["summary"]["missing_source"] += 1
                        report["actions"].append(
                            {
                                "kind": kind,
                                "id": str(obj.id),
                                "action": "skip_missing_source",
                                "current_fiscal_number": obj.fiscal_number,
                                "source": folio_info["source"],
                            }
                        )
                        continue

                    # En Notas de Ajuste, verificar coincidencia CUDS/UUID de BillingReference antes de tocar metadatos.
                    billing_ref_mismatch_id = False
                    if kind == "adjustment_note":
                        xml_bytes = _get_local_xml_bytes(obj)
                        ref = extract_xml_billing_reference(xml_bytes)
                        src = obj.source_document
                        src_cuds = str(src.cuds or "").strip().lower()
                        src_folio = ds_new_folios.get(str(src.id)) or str(src.fiscal_number or "").strip()

                        if ref["uuid"] and src_cuds and ref["uuid"].lower() != src_cuds:
                            report["summary"]["conflicts"] += 1
                            report["conflicts"].append(
                                {
                                    "kind": kind,
                                    "id": str(obj.id),
                                    "company_id": str(company.id),
                                    "target_fiscal_number": target_folio,
                                    "reason": "billing_reference_uuid_mismatch",
                                    "xml_reference_id": ref["id"],
                                    "xml_reference_uuid": ref["uuid"],
                                    "source_cuds": src.cuds,
                                }
                            )
                            continue

                        if ref["id"] and src_folio and ref["id"] != src_folio:
                            billing_ref_mismatch_id = True
                            report["summary"]["historical_discrepancies"] += 1
                            report["discrepancies"].append(
                                {
                                    "kind": kind,
                                    "id": str(obj.id),
                                    "fiscal_number": target_folio,
                                    "code": "billing_reference_id_mismatch",
                                    "xml_reference_id": ref["id"],
                                    "xml_reference_uuid": ref["uuid"],
                                    "source_document_id": str(src.id),
                                    "source_fiscal_number": src_folio,
                                    "source_cuds": src.cuds,
                                    "snapshot_preserved": (obj.source_snapshot or {}).get("fiscal_number", ""),
                                    "note": (
                                        "Inconsistencia histórica detectada: el XML aceptado es inmutable y se conserva "
                                        "junto con source_snapshot sin reemitir."
                                    ),
                                }
                            )

                    folio_owners[target_folio].append({"obj": obj, "cuds": norm_cuds})
                    if norm_cuds:
                        cuds_owners[norm_cuds].append({"obj": obj, "folio": target_folio})
                    resolved_rows.append(
                        {
                            "obj": obj,
                            "folio_info": folio_info,
                            "cuds": norm_cuds,
                            "preserve_source_snapshot": billing_ref_mismatch_id,
                        }
                    )

                conflicted_ids: set[str] = set()
                for folio, owners in folio_owners.items():
                    if len(owners) > 1:
                        distinct_cuds = {o["cuds"] for o in owners if o["cuds"]}
                        reason = "duplicate_cuds" if len(distinct_cuds) <= 1 and distinct_cuds else "fiscal_number_conflict"
                        report["summary"]["conflicts"] += 1
                        report["conflicts"].append(
                            {
                                "kind": kind,
                                "company_id": str(company.id),
                                "target_fiscal_number": folio,
                                "reason": reason,
                                "document_ids": [str(o["obj"].id) for o in owners],
                            }
                        )
                        for o in owners:
                            conflicted_ids.add(str(o["obj"].id))

                for norm_cuds, owners in cuds_owners.items():
                    if len(owners) > 1:
                        ids = [str(o["obj"].id) for o in owners]
                        if not any(i in conflicted_ids for i in ids):
                            report["summary"]["conflicts"] += 1
                            report["conflicts"].append(
                                {
                                    "kind": kind,
                                    "company_id": str(company.id),
                                    "reason": "duplicate_cuds",
                                    "document_ids": ids,
                                    "folios": [o["folio"] for o in owners],
                                }
                            )
                        conflicted_ids.update(ids)

                for item in resolved_rows:
                    obj = item["obj"]
                    if str(obj.id) in conflicted_ids:
                        continue
                    fi = item["folio_info"]
                    target_folio = fi["fiscal_number"]
                    target_prefix = fi["prefix"] or obj.prefix or default_prefix
                    target_num = fi["document_number"]
                    target_real_folio_key = build_real_folio_key(company.id, environment, target_folio)
                    target_real_cuds_key = build_real_cuds_key(company.id, environment, obj.cuds)
                    updates: dict[str, Any] = {}
                    if obj.fiscal_number != target_folio:
                        updates["fiscal_number"] = target_folio
                    if obj.document_number != target_num:
                        updates["document_number"] = target_num
                    if obj.prefix != target_prefix:
                        updates["prefix"] = target_prefix
                    if obj.real_folio_key != target_real_folio_key:
                        updates["real_folio_key"] = target_real_folio_key
                    if obj.real_cuds_key != target_real_cuds_key:
                        updates["real_cuds_key"] = target_real_cuds_key
                    if not obj.internal_reference:
                        short_tag = "DS" if kind == "support_document" else "NAS"
                        updates["internal_reference"] = f"INT-{short_tag}-{str(obj.id).replace('-', '')[:8].upper()}"

                    if kind == "adjustment_note" and not item["preserve_source_snapshot"]:
                        # Solo alinear source_snapshot cuando NO existe inconsistencia histórica en el XML aceptado.
                        new_src_folio = ds_new_folios.get(str(obj.source_document_id)) or obj.source_document.fiscal_number
                        snap = dict(obj.source_snapshot or {})
                        if new_src_folio and snap.get("fiscal_number") != new_src_folio:
                            snap["fiscal_number"] = new_src_folio
                            updates["source_snapshot"] = snap

                    if not updates:
                        report["summary"]["already_aligned"] += 1
                        continue

                    if kind == "support_document":
                        ds_new_folios[str(obj.id)] = target_folio

                    report["summary"]["to_update"] += 1
                    backup_rows.append(
                        {
                            "kind": kind,
                            "id": str(obj.id),
                            "company_id": str(company.id),
                            "environment": environment,
                            "is_simulated": obj.is_simulated,
                            "prefix": obj.prefix,
                            "document_number": obj.document_number,
                            "fiscal_number": obj.fiscal_number,
                            "internal_reference": obj.internal_reference,
                            "real_folio_key": obj.real_folio_key,
                            "real_cuds_key": obj.real_cuds_key,
                            "cuds": obj.cuds,
                            "source_snapshot": getattr(obj, "source_snapshot", None),
                        }
                    )
                    pending_updates.append((obj, updates))
                    report["actions"].append(
                        {
                            "kind": kind,
                            "id": str(obj.id),
                            "action": "update_metadata",
                            "current_fiscal_number": obj.fiscal_number,
                            "target_fiscal_number": target_folio,
                            "current_document_number": obj.document_number,
                            "target_document_number": target_num,
                            "target_prefix": target_prefix,
                            "preserve_source_snapshot": item["preserve_source_snapshot"],
                            "source": fi["source"],
                        }
                    )

        if apply_changes and pending_updates:
            ts = timezone.now().strftime("%Y%m%d_%H%M%S")
            backup_path = Path(options["backup_path"]) if options.get("backup_path") else Path(
                f"reconcile_ds_fiscal_numbers_backup_{environment}_{ts}.json"
            )
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            backup_path.write_text(
                json.dumps({"generated_at": report["generated_at"], "environment": environment, "rows": backup_rows}, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            report["backup_path"] = str(backup_path)

            with transaction.atomic():
                for obj, updates in pending_updates:
                    locked = obj.__class__.objects.select_for_update().get(pk=obj.pk)
                    for field, val in updates.items():
                        setattr(locked, field, val)
                    locked.save(update_fields=[*updates.keys(), "updated_at"])
                    report["summary"]["updated"] += 1

        self.stdout.write(json.dumps(report, indent=2, ensure_ascii=False))
