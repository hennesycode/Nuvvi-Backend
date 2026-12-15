from __future__ import annotations

import json
from django.core.management.base import BaseCommand, CommandError

from apps.companies.models import Company
from apps.radian.services.matias_client import RadianIntegrationError
from apps.support_documents.services.configuration import evaluate_ds_readiness, sync_ds_software_and_resolutions


class Command(BaseCommand):
    help = "Verifica configuración de Documento Soporte (type_id=3, resoluciones 11/15) en MATIAS Sandbox."

    def add_arguments(self, parser):
        parser.add_argument("--company-id", required=True, help="UUID de la empresa QA en Sandbox")

    def handle(self, *args, **options):
        company = Company.objects.filter(id=options["company_id"]).first()
        if not company:
            raise CommandError("Empresa no encontrada.")
        if company.environment != "sandbox":
            raise CommandError("Este comando solo puede ejecutarse en ambiente sandbox.")
        try:
            sync_data = sync_ds_software_and_resolutions(company)
            readiness = evaluate_ds_readiness(company)
        except RadianIntegrationError as exc:
            raise CommandError(f"Error MATIAS Sandbox ({exc.status_code} {exc.error_code}): {exc.message}") from exc

        self.stdout.write(
            json.dumps(
                {
                    "software_id": sync_data["config"].software_id,
                    "ds_prefix": sync_data["config"].ds_prefix,
                    "ds_resolution": sync_data["config"].ds_resolution_number,
                    "na_prefix": sync_data["config"].na_prefix,
                    "readiness": readiness,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
