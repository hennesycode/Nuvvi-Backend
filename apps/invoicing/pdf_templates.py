"""Plantilla HTML5 + CSS Carta (Letter) para representación gráfica DIAN de NUVVI."""
from __future__ import annotations

import base64
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.utils import timezone
from django.utils.html import escape

from .models import InvoiceFiscalPreparation, InvoiceVisualConfig, NumberingRangeSnapshot

TEMPLATE_VERSION = "nuvvi-carta-v3"
LOGO_PATH = Path(__file__).resolve().parent / "assets" / "logo-nuvvi.png"


@lru_cache(maxsize=1)
def _nuvvi_logo_data_uri() -> str:
    try:
        raw = LOGO_PATH.read_bytes()
        return f"data:image/png;base64,{base64.b64encode(raw).decode('ascii')}"
    except OSError:
        return ""


def _resolve_emitter_logo(company, visual, nuvvi_logo: str) -> tuple[str, str]:
    """Devuelve (logo_src, alt_text) para la cabecera principal del PDF.

    - Si emite NUVVI (``is_platform_issuer=True``), muestra el logo oficial de NUVVI
      como logo principal en la parte superior.
    - Si emite un cliente, respeta su propio logo configurado (o iniciales si no tiene).
    """
    company_logo = str(visual.logo_url or "").strip() if visual else ""
    if getattr(company, "is_platform_issuer", False):
        return (nuvvi_logo or company_logo, "Logo NUVVI")
    return (company_logo, "Logo emisor")


def _format_cop(value, *, allow_negative: bool = True) -> str:
    try:
        amount = Decimal(str(value or 0))
    except Exception:
        amount = Decimal("0")
    rounded = int(round(amount))
    if rounded == 0:
        return "$ 0"
    formatted = f"{abs(rounded):,}".replace(",", ".")
    if rounded < 0 and allow_negative:
        return f"- $ {formatted}"
    return f"$ {formatted}"


def _format_rate(rate) -> str:
    try:
        val = Decimal(str(rate or 0)).normalize()
        txt = format(val, "f")
        if "." in txt:
            txt = txt.rstrip("0").rstrip(".")
        return f"{txt}%"
    except Exception:
        return f"{rate}%"


def _format_qty(value) -> str:
    try:
        qty = Decimal(str(value or 0)).normalize()
        txt = format(qty, "f")
        if "." in txt:
            txt = txt.rstrip("0").rstrip(".")
        return txt
    except Exception:
        return str(value or "0")


def _format_dt(value) -> str:
    if not value:
        return "—"
    dt = timezone.localtime(value) if timezone.is_aware(value) else value
    return dt.strftime("%d/%m/%Y %I:%M %p")


def _initials(name: str) -> str:
    parts = [p for p in str(name or "").split() if p]
    if not parts:
        return "EM"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return f"{parts[0][0]}{parts[1][0]}".upper()


def _int_to_spanish(n: int) -> str:
    if n == 0:
        return "cero"
    unidades = ["", "uno", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho", "nueve"]
    especiales = {
        10: "diez", 11: "once", 12: "doce", 13: "trece", 14: "catorce", 15: "quince",
        16: "dieciséis", 17: "diecisiete", 18: "dieciocho", 19: "diecinueve",
        20: "veinte", 21: "veintiuno", 22: "veintidós", 23: "veintitrés", 24: "veinticuatro",
        25: "veinticinco", 26: "veintiséis", 27: "veintisiete", 28: "veintiocho", 29: "veintinueve",
    }
    decenas = ["", "", "veinte", "treinta", "cuarenta", "cincuenta", "sesenta", "setenta", "ochenta", "noventa"]
    centenas = ["", "ciento", "doscientos", "trescientos", "cuatrocientos", "quinientos", "seiscientos", "setecientos", "ochocientos", "novecientos"]

    def under_1000(num: int) -> str:
        if num == 0:
            return ""
        if num == 100:
            return "cien"
        c, rem = divmod(num, 100)
        out = [centenas[c]] if c else []
        if rem:
            if rem in especiales:
                out.append(especiales[rem])
            else:
                d, u = divmod(rem, 10)
                if d and u:
                    out.append(f"{decenas[d]} y {unidades[u]}")
                elif d:
                    out.append(decenas[d])
                else:
                    out.append(unidades[u])
        return " ".join(out)

    parts = []
    millions, rem = divmod(n, 1_000_000)
    if millions:
        parts.append("un millón" if millions == 1 else f"{_int_to_spanish(millions)} millones")
    thousands, units = divmod(rem, 1000)
    if thousands:
        if thousands == 1:
            parts.append("mil")
        else:
            txt = under_1000(thousands)
            if txt.endswith("uno"):
                txt = txt[:-1]
            parts.append(f"{txt} mil")
    if units:
        parts.append(under_1000(units))
    return " ".join(parts).strip()


def amount_to_words_cop(value) -> str:
    try:
        rounded = int(round(Decimal(str(value or 0))))
    except Exception:
        rounded = 0
    if rounded <= 0:
        return "Cero pesos M/CTE"
    words = _int_to_spanish(rounded)
    if words.endswith("uno"):
        words = words[:-1] + "un"
    unit = "peso" if rounded == 1 else "pesos"
    return f"{words.capitalize()} {unit} M/CTE"


def _qr_markup(qr_url: str, qr_data: str = "") -> str:
    if qr_data:
        trimmed = qr_data.strip()
        if trimmed.startswith("data:image/"):
            return f'<img src="{escape(trimmed)}" alt="QR DIAN" class="qr-img" />'
        if trimmed.startswith("<svg"):
            return trimmed
        if len(trimmed) > 80 and " " not in trimmed and not trimmed.startswith("http"):
            return f'<img src="data:image/png;base64,{escape(trimmed)}" alt="QR DIAN" class="qr-img" />'
    if qr_url:
        try:
            import io
            import qrcode
            import qrcode.image.svg

            qr = qrcode.QRCode(border=1, box_size=4)
            qr.add_data(qr_url)
            qr.make(fit=True)
            img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
            buf = io.BytesIO()
            img.save(buf)
            return buf.getvalue().decode("utf-8", "ignore")
        except Exception:
            pass
    return '<div class="qr-fallback">QR DIAN<br/><span>Verificable por CUFE</span></div>'


def _resolution_context(invoice, attempt) -> dict:
    prep = None
    if attempt and attempt.preparation_id:
        prep = attempt.preparation
    if not prep:
        prep = (
            invoice.preparations.filter(status=InvoiceFiscalPreparation.STATUS_PREPARED)
            .order_by("-created_at")
            .first()
        )
    res_number = prep.resolution_number if prep else ""
    prefix = (prep.prefix if prep else "") or invoice.prefix or ""
    date_from = ""
    date_up = ""
    range_from = ""
    range_up = ""
    snapshot = (
        NumberingRangeSnapshot.objects.filter(
            company=invoice.company,
            environment=invoice.environment,
            kind=NumberingRangeSnapshot.KIND_RESOLUTIONS,
            success=True,
        )
        .order_by("-fetched_at")
        .first()
    )
    if snapshot:
        for item in (snapshot.payload or {}).get("resolutions", []):
            if (res_number and str(item.get("resolution_number")) == str(res_number)) or (
                prep and prep.resolution_id and str(item.get("id")) == str(prep.resolution_id)
            ):
                res_number = str(item.get("resolution_number") or res_number)
                prefix = str(item.get("prefix") or prefix)
                date_from = str(item.get("date_from") or "")
                date_up = str(item.get("date_up") or "")
                range_from = str(item.get("range_from") or "")
                range_up = str(item.get("range_up") or "")
                break
    return {
        "resolution_number": res_number or "—",
        "prefix": prefix,
        "date_from": date_from,
        "date_up": date_up,
        "range_from": range_from,
        "range_up": range_up,
    }


def _tax_groups(lines) -> list[dict]:
    groups: dict[tuple, dict] = {}
    for line in lines:
        for tax in line.taxes.all():
            key = (tax.tax_id, str(tax.rate), tax.kind, tax.name)
            entry = groups.get(key)
            if not entry:
                entry = {
                    "name": tax.name or "Impuesto",
                    "rate": tax.rate,
                    "kind": tax.kind,
                    "taxable_base": Decimal("0.00"),
                    "amount": Decimal("0.00"),
                }
                groups[key] = entry
            entry["taxable_base"] += Decimal(str(tax.taxable_base or 0))
            entry["amount"] += Decimal(str(tax.amount or 0))
    return list(groups.values())


_DIAN_FISCAL_RESPONSIBILITIES = {
    "O-13": "Gran contribuyente",
    "O-15": "Autorretenedor de renta",
    "O-23": "Agente retenedor de IVA",
    "O-47": "Régimen Simple de Tributación",
    "R-99-PN": "No aplica - Otros",
}

_DIAN_ID_TYPES = {
    "11": "RC",
    "1": "RC",
    "12": "TI",
    "2": "TI",
    "13": "CC",
    "3": "CC",
    "21": "TE",
    "4": "TE",
    "22": "CE",
    "5": "CE",
    "31": "NIT",
    "6": "NIT",
    "41": "Pasaporte",
    "7": "Pasaporte",
    "42": "Doc. extranjero",
    "8": "Doc. extranjero",
    "50": "NIT otro país",
    "9": "NIT otro país",
    "91": "NUIP",
}


def _fiscal_responsibility_label(company) -> str:
    code = str(getattr(company, "fiscal_regime_code", "") or "").strip().upper()
    name = str(getattr(company, "fiscal_regime_name", "") or "").strip()
    mapped = _DIAN_FISCAL_RESPONSIBILITIES.get(code)
    if mapped and code != "R-99-PN":
        return f"{mapped} ({code})"
    if name and name.lower() not in {"no aplica - otros", "no aplica – otros", "r-99-pn"}:
        return f"{name} ({code})" if code else name
    if mapped:
        return f"{mapped} ({code})" if code else mapped
    return name or code or "Según RUT"


def _format_buyer_id(invoice, snapshot: dict) -> str:
    raw_code = str(
        snapshot.get("identity_document_code")
        or snapshot.get("identity_document_id")
        or ""
    ).strip()
    id_type = _DIAN_ID_TYPES.get(raw_code, str(snapshot.get("identity_document_name") or raw_code).strip())
    dni = str(invoice.customer_dni or "222222222222").strip()
    dv = str(snapshot.get("verification_digit") or "").strip()
    if id_type == "NIT" and dv and "-" not in dni:
        dni = f"{dni}-{dv}"
    return f"{id_type} {dni}".strip() if id_type else dni


def _dian_qr_url(invoice, cufe: str, summary: dict) -> str:
    raw_qr = str(summary.get("qr_dian") or "").strip()
    if invoice.environment == "production":
        if raw_qr and "catalogo-vpfe.dian.gov.co" in raw_qr:
            return raw_qr
        return f"https://catalogo-vpfe.dian.gov.co/document/searchqr?documentkey={cufe}" if cufe else ""
    # En Sandbox / Habilitación, usar URL de habilitación DIAN (no producción)
    if raw_qr and "catalogo-vpfe-hab.dian.gov.co" in raw_qr:
        return raw_qr
    return f"https://catalogo-vpfe-hab.dian.gov.co/document/searchqr?documentkey={cufe}" if cufe else ""


def build_invoice_pdf_html(invoice, *, attempt=None) -> str:
    """Construye HTML5 Carta (Letter) con separación Emisor / Adquiriente / Fabricante NUVVI."""
    company = invoice.company
    visual = InvoiceVisualConfig.objects.filter(company=company, environment=invoice.environment).first()
    colors = (visual.colors if visual else None) or {}
    tconf = (visual.template_config if visual else None) or {}

    primary = escape(str(colors.get("primary") or "#102F4B"))
    accent = escape(str(colors.get("accent") or "#246FC1"))
    nuvvi_logo = _nuvvi_logo_data_uri()
    company_logo, company_logo_alt = _resolve_emitter_logo(company, visual, nuvvi_logo)
    is_platform_emitter = bool(getattr(company, "is_platform_issuer", False))

    summary = (attempt.response_summary if attempt else None) or {}
    cufe = str(invoice.cufe or summary.get("XmlDocumentKey") or "").strip()
    qr_dian = _dian_qr_url(invoice, cufe, summary)
    qr_data = str(summary.get("qr_data") or "").strip()
    qr_svg = _qr_markup(qr_dian, qr_data)

    number = escape(invoice.fiscal_number or invoice.display_number or str(invoice.pk))
    res = _resolution_context(invoice, attempt)
    lines = list(invoice.lines.prefetch_related("taxes").order_by("position", "id"))
    payments = list(invoice.payments.all())
    tax_groups = _tax_groups(lines)

    snapshot = invoice.customer_snapshot or {}
    customer_name = escape(invoice.customer_name or "Consumidor final")
    customer_dni = escape(_format_buyer_id(invoice, snapshot))
    customer_email = escape(str(snapshot.get("email") or "—"))
    customer_phone = escape(str(snapshot.get("mobile") or snapshot.get("phone") or "—"))
    city_name = str(snapshot.get("city_name") or "").strip()
    dept_name = str(snapshot.get("department_name") or "").strip()
    addr_parts = [str(snapshot.get("address") or "").strip(), city_name, dept_name]
    customer_address = escape(", ".join(p for p in addr_parts if p) or "—")

    nit_full = f"{company.nit}-{company.verification_digit}" if company.verification_digit else str(company.nit)
    regime_label = company.accounting_regime_name or "Régimen tributario según RUT"
    resp_label = _fiscal_responsibility_label(company)
    is_credit = invoice.payment_terms == "credit"
    payment_terms = "Crédito" if is_credit else "Contado"

    discounts_total = Decimal(str(invoice.line_discount_total or 0)) + Decimal(str(invoice.global_discount_total or 0))
    subtotal_gross = Decimal(str(invoice.subtotal_gross or invoice.subtotal_net or 0))
    subtotal_net = Decimal(str(invoice.subtotal_net or 0))

    line_rows_html = []
    for idx, line in enumerate(lines, start=1):
        line_taxes = list(line.taxes.all())
        tax_label = ", ".join(
            _format_rate(t.rate) if t.kind == "percent" else _format_cop(t.amount)
            for t in line_taxes
        ) or "0%"
        line_disc = Decimal(str(line.discount_amount or 0)) + Decimal(str(line.global_discount_amount or 0))
        unit_label = line.unit_name or line.unit_code or "Unidad"
        line_rows_html.append(
            f"""
            <tr>
              <td class="c-center">{idx}</td>
              <td class="mono">{escape(line.variant_sku or '—')}</td>
              <td>
                <div class="item-name">{escape(line.product_name)}</div>
                {f'<div class="item-desc">{escape(line.description)}</div>' if line.description and line.description != line.product_name else ''}
              </td>
              <td class="c-center">{escape(unit_label)}</td>
              <td class="c-right">{escape(_format_qty(line.quantity))}</td>
              <td class="c-right">{escape(_format_cop(line.unit_price))}</td>
              <td class="c-right">{escape(_format_cop(line_disc))}</td>
              <td class="c-center">{escape(tax_label)}</td>
              <td class="c-right item-total">{escape(_format_cop(line.total))}</td>
            </tr>
            """
        )

    tax_rows_html = []
    if tax_groups:
        for grp in tax_groups:
            rate_str = _format_rate(grp["rate"]) if grp["kind"] == "percent" else "Fijo"
            base_name = str(grp["name"] or "Impuesto").split()[0]
            lbl = f"{base_name} {rate_str}" if grp["kind"] == "percent" else str(grp["name"])
            tax_rows_html.append(
                f"""
                <tr>
                  <td>{escape(lbl)}</td>
                  <td class="c-right">{escape(_format_cop(grp['taxable_base']))}</td>
                  <td class="c-right">{escape(_format_cop(grp['amount']))}</td>
                </tr>
                """
            )
    else:
        tax_rows_html.append(
            '<tr><td>Sin impuestos aplicables (Exento / Excluido)</td><td class="c-right">$ 0</td><td class="c-right">$ 0</td></tr>'
        )

    payment_rows_html = []
    credit_days = None
    credit_due = getattr(invoice, "due_date", None)
    if payments:
        for pay in payments:
            extra = []
            if pay.duration_days:
                extra.append(f"Plazo {pay.duration_days} días")
                if credit_days is None:
                    credit_days = pay.duration_days
            if pay.due_date:
                extra.append(f"Vence {pay.due_date.strftime('%d/%m/%Y')}")
                if credit_due is None:
                    credit_due = pay.due_date
            suffix = f" · {' · '.join(extra)}" if extra else ""
            payment_rows_html.append(
                f'<div class="pay-row"><span>{escape(pay.means_payment_name or "Pago")}{escape(suffix)}</span><strong>{escape(_format_cop(pay.value_paid))}</strong></div>'
            )
    else:
        extra = []
        if is_credit and credit_due:
            base_date = (invoice.issued_at.date() if invoice.issued_at else timezone.localdate())
            days_diff = max((credit_due - base_date).days, 0)
            credit_days = days_diff
            extra.append(f"Plazo {days_diff} días")
            extra.append(f"Vence {credit_due.strftime('%d/%m/%Y')}")
        suffix = f" · {' · '.join(extra)}" if extra else ""
        payment_rows_html.append(
            f'<div class="pay-row"><span>{payment_terms}{escape(suffix)}</span><strong>{escape(_format_cop(invoice.total))}</strong></div>'
        )

    if is_credit and credit_due and credit_days is None:
        base_date = (invoice.issued_at.date() if invoice.issued_at else timezone.localdate())
        credit_days = max((credit_due - base_date).days, 0)

    payment_meta_parts = [f"<strong>Forma pago:</strong> {payment_terms}"]
    if is_credit and credit_days is not None:
        payment_meta_parts.append(f"<strong>Plazo:</strong> {credit_days} días")
    if is_credit and credit_due:
        payment_meta_parts.append(f"<strong>Vence:</strong> {credit_due.strftime('%d/%m/%Y')}")
    payment_meta_html = " · ".join(payment_meta_parts)

    bank_info = escape(str(tconf.get("bank_info") or ""))
    footer_note = escape(str(tconf.get("footer_note") or ""))
    notes_text = escape(str(invoice.notes or ""))

    res_vigencia = f"{res['date_from']} al {res['date_up']}" if res["date_from"] and res["date_up"] else "Vigente"
    res_auth_date = res["date_from"] or "—"
    res_rango = f"{res['range_from']} al {res['range_up']}" if res["range_from"] and res["range_up"] else "Autorizado"
    is_sandbox = invoice.environment != "production"

    manufacturer_name = escape(
        str(getattr(settings, "NUVVI_SOFTWARE_MANUFACTURER_NAME", "Maria Paula Ramirez Ortegon") or "Maria Paula Ramirez Ortegon")
    )
    manufacturer_nit = escape(
        str(getattr(settings, "NUVVI_SOFTWARE_MANUFACTURER_NIT", "1006116883") or "1006116883").strip()
    )
    total_words = escape(amount_to_words_cop(invoice.total))

    emitter_logo_html = (
        f'<img src="{escape(company_logo)}" alt="{escape(company_logo_alt)}" />'
        if company_logo
        else f'<span class="emitter-initials">{escape(_initials(company.legal_name))}</span>'
    )
    logo_frame_class = "logo-frame logo-frame-nuvvi" if (is_platform_emitter and company_logo) else "logo-frame"

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="nuvvi-template-version" content="{TEMPLATE_VERSION}" />
  <title>Factura Electrónica {number}</title>
  <style>
    @page {{
      size: letter;
      margin: 10mm 11mm 14mm 11mm;
      @bottom-left {{
        content: "Software de facturación: NUVVI · Representación gráfica";
        font-size: 8px;
        color: #64748B;
      }}
      @bottom-right {{
        content: "Página " counter(page) " de " counter(pages);
        font-size: 8px;
        font-weight: 700;
        color: #334155;
      }}
    }}
    * {{
      box-sizing: border-box;
      -webkit-print-color-adjust: exact;
      print-color-adjust: exact;
    }}
    body {{
      margin: 0;
      padding: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      color: #0F172A;
      font-size: 10.5px;
      line-height: 1.4;
      background: #FFFFFF;
    }}
    .page {{
      width: 100%;
      max-width: 194mm;
      margin: 0 auto;
    }}
    .header {{
      display: flex;
      justify-content: space-between;
      align-items: stretch;
      gap: 14px;
      border-bottom: 2.5px solid {primary};
      padding-bottom: 11px;
      margin-bottom: 11px;
    }}
    .emitter-box {{
      flex: 1.45;
      display: flex;
      gap: 11px;
      align-items: flex-start;
    }}
    .logo-frame {{
      width: 56px;
      height: 56px;
      border: 1.5px solid #CBD5E1;
      border-radius: 10px;
      padding: 4px;
      display: flex;
      align-items: center;
      justify-content: center;
      background: #F8FCFF;
      flex-shrink: 0;
    }}
    .logo-frame-nuvvi {{
      width: 68px;
      height: 68px;
      border-color: #BDD8F5;
      background: #F4F9FF;
      padding: 6px;
    }}
    .logo-frame img {{
      max-width: 100%;
      max-height: 100%;
      object-fit: contain;
    }}
    .emitter-initials {{
      font-size: 18px;
      font-weight: 800;
      color: {primary};
      letter-spacing: 0.5px;
    }}
    .emitter-role {{
      font-size: 8.5px;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.6px;
      color: {accent};
      margin: 0 0 1px 0;
    }}
    .emitter-name {{
      font-size: 14.5px;
      font-weight: 800;
      color: {primary};
      margin: 0 0 2px 0;
    }}
    .emitter-meta {{
      font-size: 10px;
      color: #334155;
      margin: 0;
      line-height: 1.42;
    }}
    .doc-box {{
      flex: 1;
      border: 1.5px solid {primary};
      border-radius: 10px;
      padding: 9px 12px;
      background: #F8FCFF;
      text-align: right;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
    }}
    .doc-title {{
      font-size: 9.5px;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.5px;
      color: {accent};
      margin: 0;
    }}
    .doc-number {{
      font-size: 20px;
      font-weight: 800;
      color: {primary};
      margin: 2px 0;
    }}
    .doc-badge {{
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 9px;
      font-weight: 800;
      border: 1px solid #178C68;
      color: #178C68;
      background: #E6F7F1;
    }}
    .sandbox-tag {{
      display: inline-block;
      margin-top: 4px;
      padding: 2px 6px;
      border: 1px dashed #8A5A12;
      border-radius: 4px;
      font-size: 8.5px;
      font-weight: 800;
      color: #8A5A12;
      background: #FFF8E8;
    }}
    .grid-2 {{
      display: flex;
      gap: 10px;
      margin-bottom: 10px;
    }}
    .card {{
      flex: 1;
      border: 1px solid #CBD5E1;
      border-radius: 8px;
      padding: 8px 11px;
      background: #FFFFFF;
    }}
    .card-soft {{
      background: #F8FCFF;
    }}
    .card-title {{
      font-size: 9px;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.5px;
      color: {primary};
      border-bottom: 1px solid #E2E8F0;
      padding-bottom: 4px;
      margin: 0 0 5px 0;
    }}
    .kv {{
      margin: 2px 0;
      font-size: 10px;
      color: #1E293B;
    }}
    .kv strong {{
      color: #0F172A;
    }}
    table.items {{
      width: 100%;
      border-collapse: collapse;
      margin-bottom: 10px;
      border: 1px solid #CBD5E1;
    }}
    table.items thead {{
      display: table-header-group;
    }}
    table.items thead th {{
      background: {primary};
      color: #FFFFFF;
      font-size: 9px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.3px;
      padding: 7px 6px;
      border-right: 1px solid rgba(255,255,255,0.18);
    }}
    table.items tbody td {{
      padding: 6.5px 6px;
      border-bottom: 1px solid #E2E8F0;
      border-right: 1px solid #F1F5F9;
      vertical-align: top;
      font-size: 10px;
    }}
    table.items tbody tr:nth-child(even) {{
      background: #F8FAFC;
    }}
    .items-meta {{
      font-size: 9.5px;
      color: #475569;
      margin: -6px 0 10px 0;
      text-align: right;
      font-weight: 600;
    }}
    .c-center {{ text-align: center; }}
    .c-right {{ text-align: right; font-variant-numeric: tabular-nums; }}
    .mono {{ font-family: "Courier New", Courier, monospace; font-size: 9.5px; }}
    .item-name {{ font-weight: 700; color: #0F172A; }}
    .item-desc {{ font-size: 9px; color: #475569; margin-top: 1px; }}
    .item-total {{ font-weight: 800; color: #0F172A; }}
    .summary-wrap {{
      display: flex;
      gap: 10px;
      margin-bottom: 10px;
      break-inside: avoid;
    }}
    .taxes-payments {{
      flex: 1.25;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }}
    table.tax-tbl {{
      width: 100%;
      border-collapse: collapse;
      font-size: 10px;
    }}
    table.tax-tbl th {{
      text-align: left;
      font-size: 8.5px;
      text-transform: uppercase;
      color: #475569;
      border-bottom: 1px solid #CBD5E1;
      padding: 3px 4px;
    }}
    table.tax-tbl td {{
      padding: 4px;
      border-bottom: 1px solid #F1F5F9;
    }}
    .pay-row {{
      display: flex;
      justify-content: space-between;
      font-size: 10px;
      padding: 3px 0;
    }}
    .totals-card {{
      flex: 0.95;
      border: 1.5px solid {primary};
      border-radius: 8px;
      overflow: hidden;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
    }}
    .totals-body {{
      padding: 8px 12px;
    }}
    .tot-line {{
      display: flex;
      justify-content: space-between;
      padding: 3px 0;
      font-size: 10.5px;
      color: #1E293B;
      font-variant-numeric: tabular-nums;
    }}
    .tot-line strong {{ color: #0F172A; }}
    .tot-words {{
      margin-top: 5px;
      padding-top: 5px;
      border-top: 1px dashed #CBD5E1;
      font-size: 9px;
      color: #334155;
      line-height: 1.3;
    }}
    .tot-grand {{
      background: {primary};
      color: #FFFFFF;
      padding: 9px 12px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-weight: 800;
    }}
    .tot-grand .lbl {{ font-size: 10.5px; text-transform: uppercase; letter-spacing: 0.5px; }}
    .tot-grand .val {{ font-size: 16px; font-variant-numeric: tabular-nums; }}
    .notes-box {{
      border: 1px solid #CBD5E1;
      border-radius: 8px;
      padding: 7px 11px;
      margin-bottom: 9px;
      font-size: 9.5px;
      color: #334155;
      break-inside: avoid;
    }}
    .fiscal-footer {{
      border: 1.5px solid #94A3B8;
      border-radius: 10px;
      padding: 10px 12px;
      background: #F8FCFF;
      display: flex;
      gap: 12px;
      align-items: center;
      break-inside: avoid;
    }}
    .qr-box {{
      width: 108px;
      height: 108px;
      border: 1px solid #CBD5E1;
      border-radius: 6px;
      background: #FFFFFF;
      padding: 4px;
      display: flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
    }}
    .qr-box svg, .qr-img {{
      width: 98px;
      height: 98px;
      display: block;
    }}
    .qr-fallback {{
      text-align: center;
      font-size: 9px;
      font-weight: 800;
      color: #475569;
    }}
    .qr-fallback span {{ font-weight: 400; font-size: 8px; }}
    .fiscal-info {{
      flex: 1;
      min-width: 0;
    }}
    .cufe-lbl {{
      font-size: 9px;
      font-weight: 800;
      text-transform: uppercase;
      color: {primary};
      margin: 0 0 2px 0;
    }}
    .cufe-val {{
      font-family: "Courier New", Courier, monospace;
      font-size: 9.5px;
      line-height: 1.45;
      word-break: break-all;
      color: #0F172A;
      background: #FFFFFF;
      border: 1px solid #E2E8F0;
      border-radius: 4px;
      padding: 5px 7px;
      margin: 0 0 6px 0;
    }}
    .legal-note {{
      font-size: 9px;
      color: #334155;
      margin: 0;
      line-height: 1.4;
    }}
    .software-footer {{
      margin-top: 8px;
      border: 1px solid #CBD5E1;
      border-radius: 8px;
      padding: 7px 11px;
      background: #FFFFFF;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      font-size: 9px;
      color: #334155;
      break-inside: avoid;
    }}
    .software-brand {{
      display: flex;
      align-items: center;
      gap: 7px;
    }}
    .software-brand img {{
      width: 18px;
      height: 18px;
      object-fit: contain;
    }}
  </style>
</head>
<body>
  <div class="page">
    <!-- HEADER: EMPRESA EMISORA (CLIENTE QUE FACTURA) + DOCUMENTO -->
    <div class="header">
      <div class="emitter-box">
        <div class="{logo_frame_class}">{emitter_logo_html}</div>
        <div>
          <p class="emitter-role">Emisor / Facturador Electrónico</p>
          <h1 class="emitter-name">{escape(company.legal_name)}</h1>
          <p class="emitter-meta">
            <strong>NIT:</strong> {escape(nit_full)} · <strong>Régimen:</strong> {escape(regime_label)}<br/>
            <strong>Responsabilidades:</strong> {escape(resp_label)}<br/>
            <strong>Dirección:</strong> {escape(company.address or '—')} · <strong>Tel:</strong> {escape(company.mobile or company.phone or '—')} · <strong>Correo:</strong> {escape(company.email)}
          </p>
        </div>
      </div>
      <div class="doc-box">
        <div>
          <p class="doc-title">Factura Electrónica de Venta</p>
          <p class="doc-number">{number}</p>
        </div>
        <div>
          <span class="doc-badge">&#10003; Validada DIAN</span>
          {f'<div><span class="sandbox-tag">AMBIENTE DE PRUEBAS · SIN VALIDEZ FISCAL</span></div>' if is_sandbox else ''}
        </div>
      </div>
    </div>

    <!-- BODY: ADQUIRIENTE + RESOLUCIÓN DIAN Y FECHAS -->
    <div class="grid-2">
      <div class="card">
        <p class="card-title">Datos del adquiriente</p>
        <p class="kv"><strong>Razón social / Nombre:</strong> {customer_name}</p>
        <p class="kv"><strong>Identificación:</strong> {customer_dni}</p>
        <p class="kv"><strong>Dirección:</strong> {customer_address}</p>
        <p class="kv"><strong>Teléfono:</strong> {customer_phone} · <strong>Correo:</strong> {customer_email}</p>
      </div>
      <div class="card card-soft">
        <p class="card-title">Autorización DIAN y fechas</p>
        <p class="kv"><strong>Resolución DIAN:</strong> {escape(res['resolution_number'])} · <strong>Fecha aut.:</strong> {escape(res_auth_date)}</p>
        <p class="kv"><strong>Prefijo / Rango:</strong> {escape(res['prefix'] or 'Sin prefijo')} ({escape(res_rango)}) · <strong>Vigencia:</strong> {escape(res_vigencia)}</p>
        <p class="kv"><strong>Fecha y hora generación:</strong> {escape(_format_dt(invoice.issued_at))}</p>
        <p class="kv"><strong>Validación DIAN:</strong> {escape(_format_dt(invoice.validated_at))} · {payment_meta_html}</p>
      </div>
    </div>

    <!-- DETALLE DE ÍTEMS -->
    <table class="items">
      <thead>
        <tr>
          <th style="width:26px;" class="c-center">#</th>
          <th style="width:72px;">Código</th>
          <th>Descripción del bien o servicio</th>
          <th style="width:58px;" class="c-center">Unidad</th>
          <th style="width:46px;" class="c-right">Cant.</th>
          <th style="width:74px;" class="c-right">Vr. Unit.</th>
          <th style="width:62px;" class="c-right">Desc.</th>
          <th style="width:48px;" class="c-center">Imp.</th>
          <th style="width:80px;" class="c-right">Total</th>
        </tr>
      </thead>
      <tbody>
        {"".join(line_rows_html)}
      </tbody>
    </table>
    <p class="items-meta">Total de líneas / ítems: {len(lines)}</p>

    <!-- RESUMEN DE IMPUESTOS, PAGOS Y TOTALES -->
    <div class="summary-wrap">
      <div class="taxes-payments">
        <div class="card">
          <p class="card-title">Discriminación de impuestos</p>
          <table class="tax-tbl">
            <thead>
              <tr>
                <th>Tributo / Tarifa</th>
                <th class="c-right">Base gravable</th>
                <th class="c-right">Valor impuesto</th>
              </tr>
            </thead>
            <tbody>
              {"".join(tax_rows_html)}
            </tbody>
          </table>
        </div>
        <div class="card">
          <p class="card-title">Forma y medios de pago ({payment_terms})</p>
          {"".join(payment_rows_html)}
        </div>
      </div>

      <div class="totals-card">
        <div class="totals-body">
          <p class="card-title">Totales de la operación</p>
          <div class="tot-line"><span>Subtotal bruto</span><strong>{escape(_format_cop(subtotal_gross))}</strong></div>
          <div class="tot-line"><span>Descuentos</span><strong>{escape(_format_cop(-discounts_total) if discounts_total > 0 else "$ 0")}</strong></div>
          <div class="tot-line"><span>Subtotal neto</span><strong>{escape(_format_cop(subtotal_net))}</strong></div>
          <div class="tot-line"><span>Total impuestos</span><strong>{escape(_format_cop(invoice.tax_total))}</strong></div>
          <div class="tot-words"><strong>Valor en letras:</strong> {total_words}</div>
        </div>
        <div class="tot-grand">
          <span class="lbl">Total a pagar (COP)</span>
          <span class="val">{escape(_format_cop(invoice.total))}</span>
        </div>
      </div>
    </div>

    {f'<div class="notes-box"><strong>Observaciones:</strong> {notes_text}</div>' if notes_text else ''}
    {f'<div class="notes-box"><strong>Información comercial / bancaria:</strong> {bank_info}</div>' if bank_info else ''}

    <!-- FOOTER FISCAL DIAN (QR + CUFE) -->
    <div class="fiscal-footer">
      <div class="qr-box">{qr_svg}</div>
      <div class="fiscal-info">
        <p class="cufe-lbl">CUFE (Código Único de Facturación Electrónica)</p>
        <p class="cufe-val">{escape(cufe or 'No disponible')}</p>
        <p class="legal-note">
          Representación gráfica de Factura Electrónica de Venta generada conforme al Estatuto Tributario (Art. 617) y la Resolución DIAN 000165 de 2023 / 000227 de 2025.
          {f' Consulta oficial DIAN: {escape(qr_dian)}' if qr_dian else ''}
          {f' · {footer_note}' if footer_note else ''}
        </p>
      </div>
    </div>

    <!-- FOOTER DEL FABRICANTE DEL SOFTWARE (SEPARADO DEL EMISOR) -->
    <div class="software-footer">
      <div class="software-brand">
        {f'<img src="{nuvvi_logo}" alt="NUVVI" />' if nuvvi_logo else ''}
        <span>
          <strong>Software de facturación:</strong> NUVVI ·
          <strong>Fabricante:</strong> {manufacturer_name}
          {f' · <strong>NIT:</strong> {manufacturer_nit}' if manufacturer_nit else ''}
        </span>
      </div>
      <span>Representación gráfica · Formato Carta</span>
    </div>
  </div>
</body>
</html>"""


def build_note_pdf_html(note, *, attempt=None) -> str:
    """Construye HTML5 Carta (Letter) para Nota Crédito (91) o Nota Débito (92) electrónica."""
    company = note.company
    visual = InvoiceVisualConfig.objects.filter(company=company, environment=note.environment).first()
    colors = (visual.colors if visual else None) or {}
    tconf = (visual.template_config if visual else None) or {}

    primary = escape(str(colors.get("primary") or "#102F4B"))
    accent = escape(str(colors.get("accent") or "#246FC1"))
    nuvvi_logo = _nuvvi_logo_data_uri()
    note_logo, note_logo_alt = _resolve_emitter_logo(company, visual, nuvvi_logo)
    is_platform_note_emitter = bool(getattr(company, "is_platform_issuer", False))

    summary = (attempt.response_summary if attempt else None) or {}
    cude = str(note.cude or summary.get("XmlDocumentKey") or "").strip()
    qr_dian = _dian_qr_url(note, cude, summary)
    qr_data = str(summary.get("qr_data") or "").strip()
    qr_svg = _qr_markup(qr_dian, qr_data)

    is_credit = note.note_type == "credit"
    doc_title = "Nota Crédito Electrónica" if is_credit else "Nota Débito Electrónica"
    number = escape(note.fiscal_number or note.display_number or str(note.pk))
    lines = list(note.lines.prefetch_related("taxes").order_by("position", "id"))
    tax_groups = _tax_groups(lines)

    snapshot = note.customer_snapshot or {}
    customer_name = escape(note.customer_name or "Consumidor final")
    customer_dni = escape(_format_buyer_id(note, snapshot))
    customer_email = escape(str(snapshot.get("email") or "—"))
    customer_phone = escape(str(snapshot.get("mobile") or snapshot.get("phone") or "—"))
    city_name = str(snapshot.get("city_name") or "").strip()
    dept_name = str(snapshot.get("department_name") or "").strip()
    addr_parts = [str(snapshot.get("address") or "").strip(), city_name, dept_name]
    customer_address = escape(", ".join(p for p in addr_parts if p) or "—")

    nit_full = f"{company.nit}-{company.verification_digit}" if company.verification_digit else str(company.nit)
    regime_label = company.accounting_regime_name or "Régimen tributario según RUT"
    resp_label = _fiscal_responsibility_label(company)

    discounts_total = Decimal(str(note.line_discount_total or 0)) + Decimal(str(note.global_discount_total or 0))
    subtotal_gross = Decimal(str(note.subtotal_gross or note.subtotal_net or 0))
    subtotal_net = Decimal(str(note.subtotal_net or 0))

    line_rows_html = []
    for idx, line in enumerate(lines, start=1):
        line_taxes = list(line.taxes.all())
        tax_label = ", ".join(
            _format_rate(t.rate) if t.kind == "percent" else _format_cop(t.amount)
            for t in line_taxes
        ) or "0%"
        line_disc = Decimal(str(line.discount_amount or 0)) + Decimal(str(line.global_discount_amount or 0))
        unit_label = line.unit_name or line.unit_code or "Unidad"
        line_rows_html.append(
            f"""
            <tr>
              <td style="text-align:center;">{idx}</td>
              <td style="font-family:monospace;font-size:9px;">{escape(line.variant_sku or '—')}</td>
              <td>
                <div style="font-weight:700;color:#0F172A;">{escape(line.product_name)}</div>
                {f'<div style="font-size:9px;color:#475569;">{escape(line.description)}</div>' if line.description and line.description != line.product_name else ''}
              </td>
              <td style="text-align:center;">{escape(unit_label)}</td>
              <td style="text-align:right;">{escape(_format_qty(line.quantity))}</td>
              <td style="text-align:right;">{escape(_format_cop(line.unit_price))}</td>
              <td style="text-align:right;">{escape(_format_cop(line_disc))}</td>
              <td style="text-align:center;">{escape(tax_label)}</td>
              <td style="text-align:right;font-weight:700;">{escape(_format_cop(line.total))}</td>
            </tr>
            """
        )

    tax_rows_html = []
    if tax_groups:
        for grp in tax_groups:
            rate_str = _format_rate(grp["rate"]) if grp["kind"] == "percent" else "Fijo"
            base_name = str(grp["name"] or "Impuesto").split()[0]
            lbl = f"{base_name} {rate_str}" if grp["kind"] == "percent" else str(grp["name"])
            tax_rows_html.append(
                f'<tr><td>{escape(lbl)}</td><td style="text-align:right;">{escape(_format_cop(grp["taxable_base"]))}</td><td style="text-align:right;">{escape(_format_cop(grp["amount"]))}</td></tr>'
            )
    else:
        tax_rows_html.append('<tr><td>Sin impuestos aplicables (Exento / Excluido)</td><td style="text-align:right;">$ 0</td><td style="text-align:right;">$ 0</td></tr>')

    notes_text = escape(str(note.notes or ""))
    footer_note = escape(str(tconf.get("footer_note") or ""))
    is_sandbox = note.environment != "production"
    manufacturer_name = escape(
        str(getattr(settings, "NUVVI_SOFTWARE_MANUFACTURER_NAME", "Maria Paula Ramirez Ortegon") or "Maria Paula Ramirez Ortegon")
    )
    manufacturer_nit = escape(
        str(getattr(settings, "NUVVI_SOFTWARE_MANUFACTURER_NIT", "1006116883") or "1006116883").strip()
    )
    total_words = escape(amount_to_words_cop(note.total))
    inv_date_str = note.source_invoice_date.strftime("%d/%m/%Y") if note.source_invoice_date else "—"

    emitter_logo_html = (
        f'<img src="{escape(note_logo)}" alt="{escape(note_logo_alt)}" />'
        if note_logo
        else f'<span style="font-size:18px;font-weight:800;color:{primary};">{escape(_initials(company.legal_name))}</span>'
    )
    note_logo_frame_style = (
        "width:68px;height:68px;border-color:#BDD8F5;background:#F4F9FF;padding:6px;"
        if (is_platform_note_emitter and note_logo)
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="nuvvi-template-version" content="{TEMPLATE_VERSION}" />
  <title>{doc_title} {number}</title>
  <style>
    @page {{
      size: letter;
      margin: 10mm 11mm 14mm 11mm;
      @bottom-left {{ content: "Software de facturación: NUVVI · Representación gráfica"; font-size: 8px; color: #64748B; }}
      @bottom-right {{ content: "Página " counter(page) " de " counter(pages); font-size: 8px; font-weight: 700; color: #334155; }}
    }}
    * {{ box-sizing: border-box; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
    body {{ margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; color: #0F172A; font-size: 10.5px; line-height: 1.4; background: #FFFFFF; }}
    .page {{ width: 100%; max-width: 194mm; margin: 0 auto; }}
    .header {{ display: flex; justify-content: space-between; align-items: stretch; gap: 14px; border-bottom: 2.5px solid {primary}; padding-bottom: 11px; margin-bottom: 11px; }}
    .emitter-box {{ flex: 1.45; display: flex; gap: 11px; align-items: flex-start; }}
    .logo-frame {{ width: 56px; height: 56px; border: 1.5px solid #CBD5E1; border-radius: 10px; padding: 4px; display: flex; align-items: center; justify-content: center; background: #F8FCFF; flex-shrink: 0; }}
    .logo-frame-nuvvi {{
      width: 68px;
      height: 68px;
      border-color: #BDD8F5;
      background: #F4F9FF;
      padding: 6px;
    }}
    .logo-frame img {{ max-width: 100%; max-height: 100%; object-fit: contain; }}
    .doc-box {{ flex: 0.95; border: 1.5px solid {primary}; border-radius: 10px; padding: 9px 12px; background: #F8FCFF; text-align: right; display: flex; flex-direction: column; justify-content: space-between; }}
    .grid-2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 11px; }}
    .card {{ border: 1px solid #CBD5E1; border-radius: 8px; padding: 9px 11px; background: #FFFFFF; }}
    .card-soft {{ background: #F8FCFF; }}
    .card-title {{ font-size: 9px; font-weight: 800; text-transform: uppercase; letter-spacing: 0.6px; color: {accent}; margin: 0 0 5px 0; }}
    .kv {{ margin: 2px 0; font-size: 9.8px; color: #1E293B; }}
    table.items {{ width: 100%; border-collapse: collapse; margin-bottom: 6px; }}
    table.items thead th {{ background: {primary}; color: #FFFFFF; font-size: 9px; font-weight: 700; text-transform: uppercase; padding: 6px; text-align: left; border: 1px solid {primary}; }}
    table.items tbody td {{ padding: 6px; border: 1px solid #E2E8F0; font-size: 9.5px; vertical-align: top; }}
    table.items tbody tr:nth-child(even) {{ background: #F8FAFC; }}
    .summary-wrap {{ display: grid; grid-template-columns: 1.15fr 0.85fr; gap: 10px; margin: 10px 0; break-inside: avoid; }}
    table.tax-tbl {{ width: 100%; border-collapse: collapse; font-size: 9.2px; }}
    table.tax-tbl th {{ text-align: left; font-size: 8.5px; color: #475569; border-bottom: 1px solid #CBD5E1; padding: 3px 4px; }}
    table.tax-tbl td {{ padding: 4px; border-bottom: 1px solid #F1F5F9; }}
    .totals-card {{ border: 1.5px solid {primary}; border-radius: 9px; overflow: hidden; display: flex; flex-direction: column; justify-content: space-between; }}
    .totals-body {{ padding: 9px 12px; }}
    .tot-line {{ display: flex; justify-content: space-between; font-size: 10px; padding: 2.5px 0; }}
    .tot-grand {{ background: {primary}; color: #FFFFFF; padding: 9px 12px; display: flex; justify-content: space-between; align-items: center; font-weight: 800; font-size: 14px; }}
    .fiscal-footer {{ border: 1.5px solid #94A3B8; border-radius: 10px; padding: 10px 12px; background: #F8FCFF; display: flex; gap: 12px; align-items: center; break-inside: avoid; }}
    .qr-box {{ width: 108px; height: 108px; border: 1px solid #CBD5E1; border-radius: 6px; background: #FFFFFF; padding: 4px; display: flex; align-items: center; justify-content: center; flex-shrink: 0; }}
    .qr-box svg, .qr-img {{ width: 98px; height: 98px; display: block; }}
    .cufe-val {{ font-family: "Courier New", Courier, monospace; font-size: 9.5px; line-height: 1.45; word-break: break-all; background: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 4px; padding: 5px 7px; margin: 0 0 6px 0; }}
    .software-footer {{ margin-top: 8px; border: 1px solid #CBD5E1; border-radius: 8px; padding: 7px 11px; background: #FFFFFF; display: flex; justify-content: space-between; align-items: center; font-size: 9px; color: #334155; break-inside: avoid; }}
    .software-brand {{ display: flex; align-items: center; gap: 7px; }}
    .software-brand img {{ width: 18px; height: 18px; object-fit: contain; }}
  </style>
</head>
<body>
  <div class="page">
    <div class="header">
      <div class="emitter-box">
        <div class="logo-frame" style="{note_logo_frame_style}">{emitter_logo_html}</div>
        <div>
          <p style="margin:0 0 2px 0;font-size:9px;font-weight:700;text-transform:uppercase;color:{accent};">Emisor / Facturador Electrónico</p>
          <h1 style="margin:0 0 4px 0;font-size:15px;font-weight:800;color:{primary};">{escape(company.legal_name)}</h1>
          <p style="margin:0;font-size:9.5px;color:#334155;">
            <strong>NIT:</strong> {escape(nit_full)} · <strong>Régimen:</strong> {escape(regime_label)}<br/>
            <strong>Responsabilidades:</strong> {escape(resp_label)}<br/>
            <strong>Dirección:</strong> {escape(company.address or '—')} · <strong>Tel:</strong> {escape(company.mobile or company.phone or '—')} · <strong>Correo:</strong> {escape(company.email)}
          </p>
        </div>
      </div>
      <div class="doc-box">
        <div>
          <p style="margin:0;font-size:9.5px;font-weight:800;text-transform:uppercase;color:{accent};">{doc_title}</p>
          <p style="margin:4px 0;font-size:18px;font-weight:800;color:{primary};">{number}</p>
        </div>
        <div>
          <span style="display:inline-block;background:#D8F5EB;color:#137959;font-size:9px;font-weight:800;padding:3px 8px;border-radius:999px;">&#10003; Validada DIAN</span>
          {f'<div><span style="display:inline-block;margin-top:4px;background:#FEF3C7;color:#92400E;font-size:8.5px;font-weight:800;padding:2px 7px;border-radius:4px;">AMBIENTE DE PRUEBAS · SIN VALIDEZ FISCAL</span></div>' if is_sandbox else ''}
        </div>
      </div>
    </div>

    <div class="grid-2">
      <div class="card">
        <p class="card-title">Datos del adquiriente</p>
        <p class="kv"><strong>Razón social / Nombre:</strong> {customer_name}</p>
        <p class="kv"><strong>Identificación:</strong> {customer_dni}</p>
        <p class="kv"><strong>Dirección:</strong> {customer_address}</p>
        <p class="kv"><strong>Teléfono:</strong> {customer_phone} · <strong>Correo:</strong> {customer_email}</p>
      </div>
      <div class="card card-soft">
        <p class="card-title">Referencia fiscal y motivo DIAN</p>
        <p class="kv"><strong>Factura referenciada:</strong> {escape(note.source_invoice_number)} · <strong>Fecha factura:</strong> {escape(inv_date_str)}</p>
        <p class="kv"><strong>Motivo oficial ({escape(note.correction_code)}):</strong> {escape(note.correction_name)}</p>
        <p class="kv"><strong>Generación:</strong> {escape(_format_dt(note.issued_at))} · <strong>Validación:</strong> {escape(_format_dt(note.validated_at))}</p>
        <p class="kv" style="font-size:8.5px;word-break:break-all;"><strong>CUFE factura original:</strong> {escape(note.source_invoice_cufe or '—')}</p>
      </div>
    </div>

    <table class="items">
      <thead>
        <tr>
          <th style="width:26px;text-align:center;">#</th>
          <th style="width:72px;">Código</th>
          <th>Descripción del ajuste / concepto</th>
          <th style="width:58px;text-align:center;">Unidad</th>
          <th style="width:46px;text-align:right;">Cant.</th>
          <th style="width:74px;text-align:right;">Vr. Unit.</th>
          <th style="width:62px;text-align:right;">Desc.</th>
          <th style="width:48px;text-align:center;">Imp.</th>
          <th style="width:80px;text-align:right;">Total</th>
        </tr>
      </thead>
      <tbody>{"".join(line_rows_html)}</tbody>
    </table>
    <p style="font-size:9px;color:#475569;margin:0 0 8px 0;">Total de líneas / ítems: {len(lines)}</p>

    <div class="summary-wrap">
      <div class="card">
        <p class="card-title">Discriminación de impuestos</p>
        <table class="tax-tbl">
          <thead><tr><th>Tributo / Tarifa</th><th style="text-align:right;">Base gravable</th><th style="text-align:right;">Valor impuesto</th></tr></thead>
          <tbody>{"".join(tax_rows_html)}</tbody>
        </table>
      </div>
      <div class="totals-card">
        <div class="totals-body">
          <p class="card-title">Totales de la nota</p>
          <div class="tot-line"><span>Subtotal bruto</span><strong>{escape(_format_cop(subtotal_gross))}</strong></div>
          <div class="tot-line"><span>Descuentos</span><strong>{escape(_format_cop(-discounts_total) if discounts_total > 0 else "$ 0")}</strong></div>
          <div class="tot-line"><span>Subtotal neto</span><strong>{escape(_format_cop(subtotal_net))}</strong></div>
          <div class="tot-line"><span>Total impuestos</span><strong>{escape(_format_cop(note.tax_total))}</strong></div>
          <div style="font-size:8.8px;color:#334155;margin-top:5px;"><strong>Valor en letras:</strong> {total_words}</div>
        </div>
        <div class="tot-grand">
          <span>Total {doc_title.split()[0]} {doc_title.split()[1]}</span>
          <span>{escape(_format_cop(note.total))}</span>
        </div>
      </div>
    </div>

    {f'<div style="border:1px solid #CBD5E1;border-radius:6px;padding:7px 10px;margin-bottom:9px;font-size:9.3px;"><strong>Observaciones:</strong> {notes_text}</div>' if notes_text else ''}

    <div class="fiscal-footer">
      <div class="qr-box">{qr_svg}</div>
      <div style="flex:1;min-width:0;">
        <p style="font-size:9px;font-weight:800;text-transform:uppercase;color:{primary};margin:0 0 2px 0;">CUDE (Código Único de Documento Electrónico)</p>
        <p class="cufe-val">{escape(cude or 'No disponible')}</p>
        <p style="font-size:9px;color:#334155;margin:0;">
          Representación gráfica de {doc_title} generada conforme a la Resolución DIAN 000165 de 2023 / 000227 de 2025.
          {f' Consulta oficial DIAN: {escape(qr_dian)}' if qr_dian else ''}
          {f' · {footer_note}' if footer_note else ''}
        </p>
      </div>
    </div>

    <div class="software-footer">
      <div class="software-brand">
        {f'<img src="{nuvvi_logo}" alt="NUVVI" />' if nuvvi_logo else ''}
        <span><strong>Software de facturación:</strong> NUVVI · <strong>Fabricante:</strong> {manufacturer_name}{f' · <strong>NIT:</strong> {manufacturer_nit}' if manufacturer_nit else ''}</span>
      </div>
      <span>Representación gráfica · Formato Carta</span>
    </div>
  </div>
</body>
</html>"""
