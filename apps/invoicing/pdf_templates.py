"""Plantilla HTML5 + CSS Carta (Letter) para representación gráfica DIAN de NUVVI."""
from __future__ import annotations

import base64
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from django.utils import timezone
from django.utils.html import escape

from .models import InvoiceFiscalPreparation, InvoiceVisualConfig, NumberingRangeSnapshot

TEMPLATE_VERSION = "nuvvi-carta-v1"
LOGO_PATH = Path(__file__).resolve().parent / "assets" / "logo-nuvvi.png"


@lru_cache(maxsize=1)
def _nuvvi_logo_data_uri() -> str:
    try:
        raw = LOGO_PATH.read_bytes()
        return f"data:image/png;base64,{base64.b64encode(raw).decode('ascii')}"
    except OSError:
        return ""


def _format_cop(value) -> str:
    try:
        amount = Decimal(str(value or 0))
    except Exception:
        amount = Decimal("0")
    rounded = int(round(amount))
    formatted = f"{abs(rounded):,}".replace(",", ".")
    return f"- $ {formatted}" if rounded < 0 else f"$ {formatted}"


def _format_qty(value) -> str:
    try:
        qty = Decimal(str(value or 0)).normalize()
        return format(qty, "f")
    except Exception:
        return str(value or "0")


def _format_dt(value) -> str:
    if not value:
        return "—"
    dt = timezone.localtime(value) if timezone.is_aware(value) else value
    return dt.strftime("%d/%m/%Y %I:%M %p")


def _qr_markup(qr_url: str, qr_data: str = "") -> str:
    if qr_data:
        trimmed = qr_data.strip()
        if trimmed.startswith("data:image/"):
            return f'<img src="{escape(trimmed)}" alt="QR DIAN" class="qr-img" />'
        if trimmed.startswith("<svg"):
            return trimmed
        # Si MATIAS devolvió base64 puro de PNG/SVG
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
            svg = buf.getvalue().decode("utf-8", "ignore")
            return svg
        except Exception:
            pass
    return (
        '<div class="qr-fallback">QR DIAN<br/><span>Verificable por CUFE</span></div>'
    )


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


def build_invoice_pdf_html(invoice, *, attempt=None) -> str:
    """Construye HTML5 Carta (Letter) listo para Chromium y optimizado para impresión color y B/N."""
    company = invoice.company
    visual = InvoiceVisualConfig.objects.filter(company=company, environment=invoice.environment).first()
    colors = (visual.colors if visual else None) or {}
    tconf = (visual.template_config if visual else None) or {}

    primary = escape(str(colors.get("primary") or "#102F4B"))
    accent = escape(str(colors.get("accent") or "#246FC1"))
    nuvvi_logo = _nuvvi_logo_data_uri()
    company_logo = str(visual.logo_url or "").strip() if visual else ""

    summary = (attempt.response_summary if attempt else None) or {}
    cufe = str(invoice.cufe or summary.get("XmlDocumentKey") or "").strip()
    qr_dian = str(summary.get("qr_dian") or "").strip()
    if not qr_dian and cufe:
        qr_dian = f"https://catalogo-vpfe.dian.gov.co/document/searchqr?documentkey={cufe}"
    qr_data = str(summary.get("qr_data") or "").strip()
    qr_svg = _qr_markup(qr_dian, qr_data)

    number = escape(invoice.fiscal_number or invoice.display_number or str(invoice.pk))
    res = _resolution_context(invoice, attempt)
    lines = list(invoice.lines.prefetch_related("taxes").order_by("position", "id"))
    payments = list(invoice.payments.all())
    tax_groups = _tax_groups(lines)

    snapshot = invoice.customer_snapshot or {}
    customer_name = escape(invoice.customer_name or "Consumidor final")
    customer_dni = escape(str(invoice.customer_dni or "222222222222"))
    customer_email = escape(str(snapshot.get("email") or "—"))
    customer_phone = escape(str(snapshot.get("mobile") or snapshot.get("phone") or "—"))
    customer_address = escape(str(snapshot.get("address") or "—"))

    nit_full = f"{company.nit}-{company.verification_digit}" if company.verification_digit else str(company.nit)
    regime_label = company.accounting_regime_name or company.fiscal_regime_name or "Responsable según RUT"
    payment_terms = "Crédito" if invoice.payment_terms == "credit" else "Contado"

    discounts_total = Decimal(str(invoice.line_discount_total or 0)) + Decimal(str(invoice.global_discount_total or 0))
    subtotal_gross = Decimal(str(invoice.subtotal_gross or invoice.subtotal_net or 0))
    subtotal_net = Decimal(str(invoice.subtotal_net or 0))

    line_rows_html = []
    for idx, line in enumerate(lines, start=1):
        line_taxes = list(line.taxes.all())
        tax_label = ", ".join(
            f"{Decimal(str(t.rate)):g}%" if t.kind == "percent" else _format_cop(t.amount)
            for t in line_taxes
        ) or "0%"
        line_disc = Decimal(str(line.discount_amount or 0)) + Decimal(str(line.global_discount_amount or 0))
        line_rows_html.append(
            f"""
            <tr>
              <td class="c-center">{idx}</td>
              <td class="mono">{escape(line.variant_sku or '—')}</td>
              <td>
                <div class="item-name">{escape(line.product_name)}</div>
                {f'<div class="item-desc">{escape(line.description)}</div>' if line.description and line.description != line.product_name else ''}
              </td>
              <td class="c-center">{escape(line.unit_code or '94')}</td>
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
            rate_str = f"{Decimal(str(grp['rate'])):g}%" if grp["kind"] == "percent" else "Fijo"
            lbl = grp["name"] if "%" in str(grp["name"]) else f"{grp['name']} {rate_str}"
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
    if payments:
        for pay in payments:
            due = f" · Vence {pay.due_date.strftime('%d/%m/%Y')}" if pay.due_date else ""
            payment_rows_html.append(
                f'<div class="pay-row"><span>{escape(pay.means_payment_name or "Pago")}{escape(due)}</span><strong>{escape(_format_cop(pay.value_paid))}</strong></div>'
            )
    else:
        payment_rows_html.append(
            f'<div class="pay-row"><span>{payment_terms}</span><strong>{escape(_format_cop(invoice.total))}</strong></div>'
        )

    bank_info = escape(str(tconf.get("bank_info") or ""))
    footer_note = escape(str(tconf.get("footer_note") or ""))
    notes_text = escape(str(invoice.notes or ""))

    res_vigencia = f"{res['date_from']} a {res['date_up']}" if res["date_from"] and res["date_up"] else "Vigente"
    res_rango = f"{res['range_from']} al {res['range_up']}" if res["range_from"] and res["range_up"] else "Autorizado"
    is_sandbox = invoice.environment != "production"

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <title>Factura Electrónica {number}</title>
  <style>
    @page {{
      size: letter;
      margin: 10mm 11mm;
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
      font-size: 11px;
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
      padding-bottom: 12px;
      margin-bottom: 12px;
    }}
    .emitter-box {{
      flex: 1.4;
      display: flex;
      gap: 12px;
      align-items: flex-start;
    }}
    .logo-frame {{
      width: 56px;
      height: 56px;
      border: 1px solid #CBD5E1;
      border-radius: 10px;
      padding: 4px;
      display: flex;
      align-items: center;
      justify-content: center;
      background: #FFFFFF;
      flex-shrink: 0;
    }}
    .logo-frame img {{
      max-width: 100%;
      max-height: 100%;
      object-fit: contain;
    }}
    .emitter-name {{
      font-size: 15px;
      font-weight: 800;
      color: {primary};
      margin: 0 0 2px 0;
      letter-spacing: -0.2px;
    }}
    .emitter-meta {{
      font-size: 10.5px;
      color: #334155;
      margin: 0;
      line-height: 1.45;
    }}
    .doc-box {{
      flex: 1;
      border: 1.5px solid {primary};
      border-radius: 10px;
      padding: 10px 12px;
      background: #F8FCFF;
      text-align: right;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
    }}
    .doc-title {{
      font-size: 10px;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.6px;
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
      font-size: 9.5px;
      font-weight: 800;
      border: 1px solid #178C68;
      color: #178C68;
      background: #E6F7F1;
      margin-left: auto;
    }}
    .sandbox-tag {{
      display: inline-block;
      margin-top: 4px;
      padding: 2px 6px;
      border: 1px dashed #8A5A12;
      border-radius: 4px;
      font-size: 9px;
      font-weight: 700;
      color: #8A5A12;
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
      padding: 9px 11px;
      background: #FFFFFF;
    }}
    .card-soft {{
      background: #F8FCFF;
    }}
    .card-title {{
      font-size: 9.5px;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.5px;
      color: {primary};
      border-bottom: 1px solid #E2E8F0;
      padding-bottom: 4px;
      margin: 0 0 6px 0;
    }}
    .kv {{
      margin: 2px 0;
      font-size: 10.5px;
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
    table.items thead th {{
      background: {primary};
      color: #FFFFFF;
      font-size: 9.5px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.3px;
      padding: 7px 6px;
      border-right: 1px solid rgba(255,255,255,0.18);
    }}
    table.items tbody td {{
      padding: 7px 6px;
      border-bottom: 1px solid #E2E8F0;
      border-right: 1px solid #F1F5F9;
      vertical-align: top;
      font-size: 10.5px;
    }}
    table.items tbody tr:nth-child(even) {{
      background: #F8FAFC;
    }}
    .c-center {{ text-align: center; }}
    .c-right {{ text-align: right; font-variant-numeric: tabular-nums; }}
    .mono {{ font-family: "Courier New", Courier, monospace; font-size: 9.5px; }}
    .item-name {{ font-weight: 700; color: #0F172A; }}
    .item-desc {{ font-size: 9.5px; color: #475569; margin-top: 1px; }}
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
      font-size: 9px;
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
      font-size: 10.5px;
      padding: 3px 0;
    }}
    .totals-card {{
      flex: 0.9;
      border: 1.5px solid {primary};
      border-radius: 8px;
      overflow: hidden;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
    }}
    .totals-body {{
      padding: 9px 12px;
    }}
    .tot-line {{
      display: flex;
      justify-content: space-between;
      padding: 3.5px 0;
      font-size: 11px;
      color: #1E293B;
      font-variant-numeric: tabular-nums;
    }}
    .tot-line strong {{ color: #0F172A; }}
    .tot-grand {{
      background: {primary};
      color: #FFFFFF;
      padding: 9px 12px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-weight: 800;
    }}
    .tot-grand .lbl {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.5px; }}
    .tot-grand .val {{ font-size: 16px; font-variant-numeric: tabular-nums; }}
    .notes-box {{
      border: 1px solid #CBD5E1;
      border-radius: 8px;
      padding: 8px 11px;
      margin-bottom: 10px;
      font-size: 10px;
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
      width: 92px;
      height: 92px;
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
      width: 82px;
      height: 82px;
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
      font-size: 9.5px;
      font-weight: 800;
      text-transform: uppercase;
      color: {primary};
      margin: 0 0 2px 0;
    }}
    .cufe-val {{
      font-family: "Courier New", Courier, monospace;
      font-size: 9.5px;
      word-break: break-all;
      color: #0F172A;
      background: #FFFFFF;
      border: 1px solid #E2E8F0;
      border-radius: 4px;
      padding: 4px 6px;
      margin: 0 0 5px 0;
    }}
    .legal-note {{
      font-size: 9px;
      color: #475569;
      margin: 0;
      line-height: 1.35;
    }}
    .powered-row {{
      margin-top: 8px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 9px;
      color: #64748B;
      border-top: 1px solid #E2E8F0;
      padding-top: 6px;
    }}
    .powered-brand {{
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-weight: 700;
      color: {primary};
    }}
    .powered-brand img {{
      width: 14px;
      height: 14px;
      object-fit: contain;
    }}
  </style>
</head>
<body>
  <div class="page">
    <div class="header">
      <div class="emitter-box">
        <div class="logo-frame">
          {f'<img src="{escape(company_logo or nuvvi_logo)}" alt="Logo" />' if (company_logo or nuvvi_logo) else '<strong>NUVVI</strong>'}
        </div>
        <div>
          <h1 class="emitter-name">{escape(company.legal_name)}</h1>
          <p class="emitter-meta">
            <strong>NIT:</strong> {escape(nit_full)} · <strong>Régimen:</strong> {escape(regime_label)}<br/>
            <strong>Dirección:</strong> {escape(company.address or '—')} · <strong>Tel:</strong> {escape(company.mobile or company.phone or '—')}<br/>
            <strong>Correo:</strong> {escape(company.email)}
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
          {f'<div><span class="sandbox-tag">AMBIENTE SANDBOX (PRUEBAS)</span></div>' if is_sandbox else ''}
        </div>
      </div>
    </div>

    <div class="grid-2">
      <div class="card">
        <p class="card-title">Datos del adquiriente</p>
        <p class="kv"><strong>Razón social / Nombre:</strong> {customer_name}</p>
        <p class="kv"><strong>Documento / NIT:</strong> {customer_dni}</p>
        <p class="kv"><strong>Dirección:</strong> {customer_address}</p>
        <p class="kv"><strong>Teléfono:</strong> {customer_phone} · <strong>Correo:</strong> {customer_email}</p>
      </div>
      <div class="card card-soft">
        <p class="card-title">Autorización DIAN y fechas</p>
        <p class="kv"><strong>Resolución DIAN:</strong> {escape(res['resolution_number'])} {f"(Prefijo {escape(res['prefix'])})" if res['prefix'] else ""}</p>
        <p class="kv"><strong>Rango autorizado:</strong> {escape(res_rango)} · <strong>Vigencia:</strong> {escape(res_vigencia)}</p>
        <p class="kv"><strong>Fecha emisión:</strong> {escape(_format_dt(invoice.issued_at))}</p>
        <p class="kv"><strong>Validación DIAN:</strong> {escape(_format_dt(invoice.validated_at))} · <strong>Pago:</strong> {payment_terms}</p>
      </div>
    </div>

    <table class="items">
      <thead>
        <tr>
          <th style="width:28px;" class="c-center">#</th>
          <th style="width:74px;">Código</th>
          <th>Descripción del bien o servicio</th>
          <th style="width:42px;" class="c-center">Und.</th>
          <th style="width:52px;" class="c-right">Cant.</th>
          <th style="width:76px;" class="c-right">Vr. Unit.</th>
          <th style="width:66px;" class="c-right">Desc.</th>
          <th style="width:54px;" class="c-center">Imp.</th>
          <th style="width:82px;" class="c-right">Total</th>
        </tr>
      </thead>
      <tbody>
        {"".join(line_rows_html)}
      </tbody>
    </table>

    <div class="summary-wrap">
      <div class="taxes-payments">
        <div class="card">
          <p class="card-title">Detalle de impuestos</p>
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
          <p class="card-title">Medios de pago</p>
          {"".join(payment_rows_html)}
        </div>
      </div>

      <div class="totals-card">
        <div class="totals-body">
          <p class="card-title">Totales de la factura</p>
          <div class="tot-line"><span>Subtotal bruto</span><strong>{escape(_format_cop(subtotal_gross))}</strong></div>
          <div class="tot-line"><span>Descuentos</span><strong>-{escape(_format_cop(discounts_total))}</strong></div>
          <div class="tot-line"><span>Subtotal neto</span><strong>{escape(_format_cop(subtotal_net))}</strong></div>
          <div class="tot-line"><span>Total impuestos</span><strong>{escape(_format_cop(invoice.tax_total))}</strong></div>
        </div>
        <div class="tot-grand">
          <span class="lbl">Total a pagar (COP)</span>
          <span class="val">{escape(_format_cop(invoice.total))}</span>
        </div>
      </div>
    </div>

    {f'<div class="notes-box"><strong>Observaciones:</strong> {notes_text}</div>' if notes_text else ''}
    {f'<div class="notes-box"><strong>Información comercial / bancaria:</strong> {bank_info}</div>' if bank_info else ''}

    <div class="fiscal-footer">
      <div class="qr-box">{qr_svg}</div>
      <div class="fiscal-info">
        <p class="cufe-lbl">CUFE (Código Único de Facturación Electrónica)</p>
        <p class="cufe-val">{escape(cufe or 'No disponible')}</p>
        <p class="legal-note">
          Representación gráfica de Factura Electrónica de Venta generada y validada conforme al Estatuto Tributario (Art. 617) y la Resolución DIAN 000165 de 2023.
          {f' Verificable en: {escape(qr_dian)}' if qr_dian else ''}
          {f' · {footer_note}' if footer_note else ''}
        </p>
      </div>
    </div>

    <div class="powered-row">
      <span class="powered-brand">
        {f'<img src="{nuvvi_logo}" alt="Nuvvi" />' if nuvvi_logo else ''}
        Representación gráfica generada por NUVVI
      </span>
      <span>Plantilla {TEMPLATE_VERSION} · Formato Carta</span>
    </div>
  </div>
</body>
</html>"""
