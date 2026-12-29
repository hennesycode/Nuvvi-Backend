from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import urlencode

from django.core.management.base import BaseCommand, CommandError

from apps.companies.models import Company, CompanyProviderLink
from apps.dian.matias_service import decrypt_secret, get_connection, matias_request
from apps.invoicing.documents import _fetch_xml
from apps.pos.models import PosFiscalEmissionAttempt


def _local(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


def _ns_map(raw_xml: bytes) -> dict[str, str]:
    prefixes: dict[str, str] = {}
    try:
        from io import BytesIO

        for _, elem in ET.iterparse(BytesIO(raw_xml), events=("start-ns",)):
            prefix, uri = elem
            prefixes[prefix or "default"] = uri
    except Exception:
        pass
    return prefixes


def _val_info(elem: ET.Element | None) -> dict[str, Any] | None:
    if elem is None:
        return None
    text = elem.text if elem.text is not None else ""
    stripped = text.strip()
    return {
        "text": text,
        "stripped": stripped,
        "has_invisible_or_ws": text != stripped or any(ord(c) < 32 or ord(c) == 160 or 0x200B <= ord(c) <= 0x200F for c in text),
        "attrib": dict(elem.attrib),
    }


def _find_first(node: ET.Element | None, *path_local_names: str) -> ET.Element | None:
    cur = node
    for part in path_local_names:
        if cur is None:
            return None
        nxt = None
        for child in cur:
            if _local(child.tag) == part:
                nxt = child
                break
        cur = nxt
    return cur


def _extract_party_fields(party_container: ET.Element | None) -> dict[str, Any]:
    party = _find_first(party_container, "Party")
    tax_scheme = _find_first(party, "PartyTaxScheme")
    phys_addr = _find_first(party, "PhysicalLocation", "Address")
    reg_addr = _find_first(tax_scheme, "RegistrationAddress")
    addr = reg_addr if reg_addr is not None else phys_addr
    return {
        "company_id": _val_info(_find_first(tax_scheme, "CompanyID")),
        "registration_name": _val_info(_find_first(tax_scheme, "RegistrationName")),
        "tax_level_code": _val_info(_find_first(tax_scheme, "TaxLevelCode")),
        "address_id_dane": _val_info(_find_first(addr, "ID")),
        "city_name": _val_info(_find_first(addr, "CityName")),
        "country_subentity_code": _val_info(_find_first(addr, "CountrySubentityCode")),
        "country_code": _val_info(_find_first(addr, "Country", "IdentificationCode")),
        "physical_address_id_dane": _val_info(_find_first(phys_addr, "ID")),
        "physical_subentity_code": _val_info(_find_first(phys_addr, "CountrySubentityCode")),
    }


def parse_ubl_xml_fields(raw_xml: bytes) -> dict[str, Any]:
    """Extrae de forma determinista los nodos que dispararon rechazos/notificaciones DIAN en DPOS."""
    root = ET.fromstring(raw_xml)
    lines = []
    for child in root:
        if _local(child.tag) in {"InvoiceLine", "CreditNoteLine", "DebitNoteLine"}:
            qty_el = _find_first(child, "InvoicedQuantity")
            if qty_el is None:
                qty_el = _find_first(child, "CreditedQuantity")
            if qty_el is None:
                qty_el = _find_first(child, "DebitedQuantity")
            std_id_el = _find_first(child, "Item", "StandardItemIdentification", "ID")
            lines.append(
                {
                    "quantity": _val_info(qty_el),
                    "line_extension_amount": _val_info(_find_first(child, "LineExtensionAmount")),
                    "standard_item_id": _val_info(std_id_el),
                }
            )
    totals = _find_first(root, "LegalMonetaryTotal")
    if totals is None:
        totals = _find_first(root, "RequestedMonetaryTotal")
    tax_subtotals = []
    for child in root:
        if _local(child.tag) == "TaxTotal":
            for sub in child:
                if _local(sub.tag) == "TaxSubtotal":
                    tax_subtotals.append(
                        {
                            "taxable_amount": _val_info(_find_first(sub, "TaxableAmount")),
                            "tax_amount": _val_info(_find_first(sub, "TaxAmount")),
                            "tax_scheme_id": _val_info(_find_first(sub, "TaxCategory", "TaxScheme", "ID")),
                        }
                    )
    payments = []
    for child in root:
        if _local(child.tag) == "PaymentMeans":
            payments.append(
                {
                    "id": _val_info(_find_first(child, "ID")),
                    "payment_means_code": _val_info(_find_first(child, "PaymentMeansCode")),
                }
            )
    return {
        "root_tag": root.tag,
        "namespaces": _ns_map(raw_xml),
        "ubl_version": _val_info(_find_first(root, "UBLVersionID")),
        "customization_id": _val_info(_find_first(root, "CustomizationID")),
        "profile_id": _val_info(_find_first(root, "ProfileID")),
        "profile_execution_id": _val_info(_find_first(root, "ProfileExecutionID")),
        "id": _val_info(_find_first(root, "ID")),
        "document_currency_code": _val_info(_find_first(root, "DocumentCurrencyCode")),
        "supplier": _extract_party_fields(_find_first(root, "AccountingSupplierParty")),
        "customer": _extract_party_fields(_find_first(root, "AccountingCustomerParty")),
        "legal_monetary_total": {
            "line_extension_amount": _val_info(_find_first(totals, "LineExtensionAmount")),
            "tax_exclusive_amount": _val_info(_find_first(totals, "TaxExclusiveAmount")),
            "tax_inclusive_amount": _val_info(_find_first(totals, "TaxInclusiveAmount")),
            "payable_amount": _val_info(_find_first(totals, "PayableAmount")),
        },
        "tax_subtotals": tax_subtotals,
        "payment_means": payments,
        "lines": lines,
    }


def _diff_dicts(a: Any, b: Any, prefix: str = "") -> list[dict[str, Any]]:
    diffs: list[dict[str, Any]] = []
    if type(a) is not type(b):
        diffs.append({"path": prefix or "/", "accepted": a, "rejected": b})
        return diffs
    if isinstance(a, dict):
        for key in sorted(set(a.keys()) | set(b.keys())):
            sub_path = f"{prefix}.{key}" if prefix else key
            if key not in a:
                diffs.append({"path": sub_path, "accepted": None, "rejected": b[key]})
            elif key not in b:
                diffs.append({"path": sub_path, "accepted": a[key], "rejected": None})
            else:
                diffs.extend(_diff_dicts(a[key], b[key], sub_path))
        return diffs
    if isinstance(a, list):
        max_len = max(len(a), len(b))
        for idx in range(max_len):
            sub_path = f"{prefix}[{idx}]"
            if idx >= len(a):
                diffs.append({"path": sub_path, "accepted": None, "rejected": b[idx]})
            elif idx >= len(b):
                diffs.append({"path": sub_path, "accepted": a[idx], "rejected": None})
            else:
                diffs.extend(_diff_dicts(a[idx], b[idx], sub_path))
        return diffs
    if a != b:
        diffs.append({"path": prefix or "/", "accepted": a, "rejected": b})
    return diffs


class Command(BaseCommand):
    help = "Compara en solo lectura los XML reales de un documento POS aceptado (ej. DPOS2) y uno rechazado (ej. DPOS5) en Sandbox."

    def add_arguments(self, parser):
        parser.add_argument("--company-nit", required=True, help="NIT/documento de la empresa en Sandbox.")
        parser.add_argument("--accepted-uuid", required=True, help="UUID MATIAS del documento aceptado (ej. DPOS2).")
        parser.add_argument("--rejected-uuid", required=True, help="UUID MATIAS del documento rechazado (ej. DPOS5).")
        parser.add_argument("--environment", default="sandbox", choices=["sandbox", "production"])

    def handle(self, *args, **options):
        env = options["environment"]
        nit = "".join(ch for ch in str(options["company_nit"]) if ch.isdigit())
        company = Company.objects.filter(environment=env, nit=nit).first()
        if not company:
            raise CommandError(f"Empresa con NIT {nit} no encontrada en ambiente {env}.")
        link = CompanyProviderLink.objects.filter(
            company=company, provider=CompanyProviderLink.PROVIDER_MATIAS, environment=env
        ).exclude(matias_client_uuid="").first()
        if not link:
            raise CommandError(f"La empresa {company.legal_name} no tiene matias_client_uuid en {env}.")

        conn = get_connection(env)
        token = decrypt_secret(conn.encrypted_access_token)
        client_uuid = link.matias_client_uuid
        q = urlencode({"client_uuid": client_uuid})

        def _inspect(doc_uuid: str) -> dict[str, Any]:
            doc_resp = matias_request(conn, f"/documents/{doc_uuid}?{q}", method="GET", token=token, timeout=20)
            files_resp = matias_request(conn, f"/documents/{doc_uuid}/files?{q}", method="GET", token=token, timeout=20)
            xml_fields: dict[str, Any] | None = None
            xml_source = ""
            xml_error = ""
            try:
                raw_xml, used_id, _ = _fetch_xml(conn, token, [doc_uuid], client_uuid=client_uuid)
                xml_source = used_id
                xml_fields = parse_ubl_xml_fields(raw_xml)
            except Exception as exc:
                xml_error = str(exc)
            local_att = (
                PosFiscalEmissionAttempt.objects.filter(company=company, environment=env, matias_uuid=doc_uuid)
                .order_by("-attempt_number")
                .first()
            )
            return {
                "uuid": doc_uuid,
                "document_status_http": doc_resp.get("status_code"),
                "files_status_http": files_resp.get("status_code"),
                "files_keys": list((files_resp.get("data") or {}).keys()) if isinstance(files_resp.get("data"), dict) else [],
                "xml_source": xml_source,
                "xml_error": xml_error,
                "xml_fields": xml_fields,
                "local_request_payload": local_att.payload if local_att else None,
            }

        accepted = _inspect(options["accepted_uuid"])
        rejected = _inspect(options["rejected_uuid"])
        xml_diffs = (
            _diff_dicts(accepted["xml_fields"], rejected["xml_fields"])
            if accepted["xml_fields"] and rejected["xml_fields"]
            else []
        )
        output = {
            "company": company.legal_name,
            "environment": env,
            "client_uuid": client_uuid,
            "accepted": accepted,
            "rejected": rejected,
            "xml_diffs": xml_diffs,
        }
        self.stdout.write(json.dumps(output, indent=2, ensure_ascii=False))
