"""Respaldo independiente de documentos fiscales y metadatos asociados."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.invoicing.document_storage import get_document_storage
from apps.invoicing.models import EmailBrandingConfig, InvoiceDocument, InvoiceVisualConfig


class Command(BaseCommand):
    help = "Copia documentos fiscales disponibles y sus metadatos a un directorio independiente."

    def add_arguments(self, parser):
        parser.add_argument("--dest", required=True, help="Directorio destino del respaldo.")
        parser.add_argument("--company", default="", help="UUID de empresa (opcional).")
        parser.add_argument("--environment", default="", help="sandbox|production (opcional).")

    def handle(self, *args, **options):
        documents = InvoiceDocument.objects.filter(status=InvoiceDocument.STATUS_AVAILABLE)
        if options["company"]:
            documents = documents.filter(company_id=options["company"])
        if options["environment"]:
            documents = documents.filter(environment=options["environment"])
        storage = get_document_storage()
        root = Path(options["dest"]) / datetime.now().strftime("%Y%m%d-%H%M%S")
        (root / "objects").mkdir(parents=True, exist_ok=True)
        manifest = {
            "generated_at": timezone.now().isoformat(),
            "documents": [],
            "visual_configs": [],
            "branding_configs": [],
            "missing": [],
        }
        for document in documents.iterator():
            try:
                data = storage.get(document.storage_key)
            except Exception as exc:  # noqa: BLE001
                manifest["missing"].append({"id": str(document.pk), "error": str(exc)[:200]})
                continue
            sha256 = hashlib.sha256(data).hexdigest()
            if document.sha256 and sha256 != document.sha256:
                raise CommandError(f"Integridad inválida para el documento {document.pk}.")
            extension = Path(document.name or "").suffix or ".bin"
            relative = f"objects/{sha256}{extension}"
            (root / relative).write_bytes(data)
            manifest["documents"].append(
                {
                    "id": str(document.pk),
                    "invoice_id": str(document.invoice_id),
                    "company_id": str(document.company_id),
                    "environment": document.environment,
                    "document_type": document.document_type,
                    "source": document.source,
                    "provider_identifier": document.provider_identifier,
                    "name": document.name,
                    "mime_type": document.mime_type,
                    "size_bytes": document.size_bytes,
                    "sha256": sha256,
                    "storage_key": document.storage_key,
                    "version": document.version,
                    "template_id": document.template_id,
                    "status": document.status,
                    "integrity_status": document.integrity_status,
                    "retrieved_at": document.retrieved_at.isoformat() if document.retrieved_at else None,
                    "verified_at": document.verified_at.isoformat() if document.verified_at else None,
                    "file": relative,
                }
            )
        for config in InvoiceVisualConfig.objects.all().iterator():
            manifest["visual_configs"].append(
                {
                    "company_id": str(config.company_id),
                    "environment": config.environment,
                    "template_id": config.template_id,
                    "template_name": config.template_name,
                    "logo_asset_id": str(config.logo_asset_id) if config.logo_asset_id else "",
                    "logo_storage_key": config.logo_storage_key,
                    "logo_sha256": config.logo_sha256,
                    "logo_synced_sha256": config.logo_synced_sha256,
                    "logo_sync_status": config.logo_sync_status,
                    "logo_remote_ref": config.logo_remote_ref,
                    "colors": config.colors,
                    "template_config": config.template_config,
                }
            )
        for config in EmailBrandingConfig.objects.all().iterator():
            manifest["branding_configs"].append(
                {
                    "environment": config.environment,
                    "email_type": config.email_type,
                    "configuration": config.configuration,
                    "logo_asset_id": config.logo_asset_id,
                    "logo_url": config.logo_url,
                    "is_active": config.is_active,
                }
            )
        (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        self.stdout.write(
            self.style.SUCCESS(
                f"Respaldo en {root}: {len(manifest['documents'])} documentos, "
                f"{len(manifest['missing'])} faltantes."
            )
        )
