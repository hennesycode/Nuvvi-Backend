"""Verifica y restaura un respaldo documental independiente."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.invoicing.document_storage import get_document_storage
from apps.invoicing.models import InvoiceDocument, SalesInvoice


class Command(BaseCommand):
    help = "Verifica un respaldo y opcionalmente restaura objetos y metadatos faltantes."

    def add_arguments(self, parser):
        parser.add_argument("--source", required=True, help="Directorio del respaldo (contiene manifest.json).")
        parser.add_argument("--restore-objects", action="store_true", help="Reescribe objetos faltantes en el almacenamiento.")
        parser.add_argument("--restore-metadata", action="store_true", help="Recrea metadatos faltantes si la factura existe.")

    def handle(self, *args, **options):
        source = Path(options["source"])
        manifest_path = source / "manifest.json"
        if not manifest_path.exists():
            raise CommandError("No se encontró manifest.json en el respaldo.")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        storage = get_document_storage()
        verified = restored = recreated = missing = 0
        for entry in manifest.get("documents", []):
            path = source / entry["file"]
            if not path.exists():
                missing += 1
                continue
            data = path.read_bytes()
            sha256 = hashlib.sha256(data).hexdigest()
            if sha256 != entry["sha256"]:
                raise CommandError(f"Archivo alterado en el respaldo: {entry['file']}.")
            document = InvoiceDocument.objects.filter(pk=entry["id"]).first()
            if not document and options["restore_metadata"]:
                invoice = SalesInvoice.objects.filter(pk=entry["invoice_id"]).first()
                if invoice:
                    document, _ = InvoiceDocument.objects.update_or_create(
                        id=entry["id"],
                        defaults={
                            "company_id": entry["company_id"],
                            "environment": entry["environment"],
                            "invoice": invoice,
                            "document_type": entry["document_type"],
                            "version": entry["version"],
                            "source": entry["source"],
                            "provider_identifier": entry["provider_identifier"],
                            "name": entry["name"],
                            "mime_type": entry["mime_type"],
                            "size_bytes": entry["size_bytes"],
                            "sha256": entry["sha256"],
                            "storage_key": entry["storage_key"],
                            "status": entry["status"],
                            "template_id": entry["template_id"],
                            "integrity_status": entry["integrity_status"],
                        },
                    )
                    recreated += 1
            if document and document.sha256 and document.sha256 != sha256:
                raise CommandError(f"El respaldo no coincide con los metadatos del documento {entry['id']}.")
            if options["restore_objects"] and not storage.exists(entry["storage_key"]):
                storage.put(entry["storage_key"], data, content_type=entry["mime_type"] or "application/octet-stream")
                restored += 1
            verified += 1
        self.stdout.write(
            self.style.SUCCESS(
                f"Respaldo verificado: {verified} documentos, {restored} objetos restaurados, "
                f"{recreated} metadatos recreados, {missing} archivos faltantes."
            )
        )
