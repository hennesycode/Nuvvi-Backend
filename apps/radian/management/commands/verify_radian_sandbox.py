from __future__ import annotations

import json
from django.core.management.base import BaseCommand, CommandError

from apps.companies.models import Company
from apps.radian.services.configuration import bootstrap_radian_for_company, set_events_mode
from apps.radian.services.matias_client import RadianIntegrationError


class Command(BaseCommand):
    help = "Verifica la conectividad real de RADIAN contra MATIAS Sandbox para una empresa."

    def add_arguments(self, parser):
        parser.add_argument("--company-id", required=True, help="UUID de la empresa de pruebas")
        parser.add_argument(
            "--enforce-manual",
            action="store_true",
            help="Fuerza send_events=false en MATIAS si estuviera en automático",
        )

    def handle(self, *args, **options):
        company = Company.objects.filter(id=options["company_id"]).first()
        if not company:
            raise CommandError("Empresa no encontrada.")
        if company.environment != "sandbox":
            raise CommandError("Este comando solo puede ejecutarse en ambiente sandbox.")

        try:
            report = bootstrap_radian_for_company(company, sync_remote=True)
            if options["enforce_manual"] and report.get("remote_mode_mismatch"):
                set_events_mode(company, send_events=False)
                report = bootstrap_radian_for_company(company, sync_remote=True)
        except RadianIntegrationError as exc:
            raise CommandError(f"Error MATIAS Sandbox ({exc.status_code} {exc.error_code}): {exc.message}") from exc

        self.stdout.write(json.dumps(report, indent=2, ensure_ascii=False, default=str))
