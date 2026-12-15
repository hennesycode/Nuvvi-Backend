"""Plantillas HTML responsivas y asunto DIAN para envío de facturas electrónicas."""
from __future__ import annotations

from decimal import Decimal

from django.conf import settings
from django.utils import timezone
from django.utils.html import escape


def _format_cop(value) -> str:
    try:
        amount = Decimal(str(value or 0))
    except Exception:
        amount = Decimal("0")
    rounded = int(round(amount))
    formatted = f"{abs(rounded):,}".replace(",", ".")
    return f"- $ {formatted}" if rounded < 0 else f"$ {formatted}"


def _invoice_number(invoice) -> str:
    return (invoice.fiscal_number or invoice.display_number or str(invoice.pk)).strip()


def build_invoice_email_subject(invoice) -> str:
    """Genera el asunto conforme al estándar DIAN (Anexo Técnico UBL 2.1)."""
    company = invoice.company
    nit = "".join(ch for ch in str(company.nit or "") if ch.isdigit()) or str(company.nit or "")
    legal_name = " ".join(str(company.legal_name or "").split())
    number = _invoice_number(invoice)
    brand = str(getattr(settings, "EMAIL_BRAND_NAME", "NUVVI") or "NUVVI").strip()
    if getattr(settings, "EMAIL_DIAN_SUBJECT_FORMAT", True):
        return f"{nit};{legal_name};{number};01;{brand}"
    return f"Nueva Factura Electrónica {number} - {legal_name} | {brand}"


def _tax_summary_rows(invoice) -> list[dict]:
    groups: dict[tuple, dict] = {}
    for line in invoice.lines.prefetch_related("taxes").all():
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


def build_invoice_email_content(invoice, *, view_url: str = "", attachment_names: tuple[str, ...] = ()) -> tuple[str, str]:
    """Construye (html_body, text_body) responsivo con marca Nuvvi y resumen fiscal."""
    company = invoice.company
    number = escape(_invoice_number(invoice))
    customer_name = escape(invoice.customer_name or "Cliente")
    company_name = escape(company.legal_name or "Emisor")
    company_nit = escape(str(company.nit or ""))
    brand_name = escape(str(getattr(settings, "EMAIL_BRAND_NAME", "NUVVI") or "NUVVI").strip())
    logo_url = escape(str(getattr(settings, "EMAIL_BRAND_LOGO_URL", "https://nuvvi.cloud/logo-favicon-nuvvi.png") or "").strip())

    if not view_url:
        base_front = str(getattr(settings, "FRONTEND_PUBLIC_URL", "https://nuvvi.cloud") or "https://nuvvi.cloud").rstrip("/")
        view_url = f"{base_front}/app/facturacion?invoice={invoice.pk}"
    safe_view_url = escape(view_url)

    issued_dt = invoice.validated_at or invoice.issued_at or timezone.now()
    local_dt = timezone.localtime(issued_dt) if timezone.is_aware(issued_dt) else issued_dt
    date_label = local_dt.strftime("%d/%m/%Y")

    payment_label = "Crédito" if invoice.payment_terms == "credit" else "Contado"
    discounts_total = Decimal(str(invoice.line_discount_total or 0)) + Decimal(str(invoice.global_discount_total or 0))
    discounts_str = f"-{_format_cop(discounts_total)}" if discounts_total > 0 else "$ 0"
    subtotal_gross = Decimal(str(invoice.subtotal_gross or invoice.subtotal_net or 0))
    total_amount = Decimal(str(invoice.total or 0))
    cufe = escape(invoice.cufe or "Disponible en el XML adjunto")

    tax_rows = _tax_summary_rows(invoice)
    tax_html_parts = []
    tax_text_parts = []
    if tax_rows:
        for row in tax_rows:
            rate_str = f"{Decimal(str(row['rate'])):g}%" if row["kind"] == "percent" else "fijo"
            label = row["name"] if "%" in str(row["name"]) else f"{row['name']} {rate_str}"
            base_str = _format_cop(row["taxable_base"])
            amt_str = _format_cop(row["amount"])
            tax_html_parts.append(
                f'<tr>'
                f'<td style="padding:5px 0; font-weight:600;">{escape(label)} '
                f'<span style="font-weight:400; color:#6C8398;">(Base {escape(base_str)})</span></td>'
                f'<td align="right" style="padding:5px 0; font-weight:700; color:#102F4B;">{escape(amt_str)}</td>'
                f'</tr>'
            )
            tax_text_parts.append(f"- {label} (Base {base_str}): {amt_str}")
    else:
        amt_str = _format_cop(invoice.tax_total)
        tax_html_parts.append(
            f'<tr>'
            f'<td style="padding:5px 0; font-weight:600;">Impuestos</td>'
            f'<td align="right" style="padding:5px 0; font-weight:700; color:#102F4B;">{escape(amt_str)}</td>'
            f'</tr>'
        )
        tax_text_parts.append(f"- Impuestos: {amt_str}")

    if attachment_names:
        att_html = "".join(
            f'<p style="margin:0 0 4px 0; font-size:13px; color:#102F4B;">• <strong>{escape(name)}</strong></p>'
            for name in attachment_names
        )
        att_text = "\n".join(f"  * {name}" for name in attachment_names)
    else:
        att_html = '<p style="margin:0 0 4px 0; font-size:13px; color:#526E85;">• Representación gráfica y documento electrónico disponible en el enlace.</p>'
        att_text = "  * Disponible en el enlace de la factura."

    logo_img_html = (
        f'<img src="{logo_url}" alt="{brand_name}" width="40" height="40" '
        f'style="display:block; width:40px; height:40px; border-radius:10px; object-fit:contain;" />'
        if logo_url
        else f'<span style="color:#246FC1; font-size:20px; font-weight:800; line-height:40px;">{brand_name[:1]}</span>'
    )

    html_body = f"""<!DOCTYPE html>
<html lang="es" xmlns="http://www.w3.org/1999/xhtml">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="color-scheme" content="light dark" />
  <meta name="supported-color-schemes" content="light dark" />
  <meta http-equiv="X-UA-Compatible" content="IE=edge" />
  <title>Factura Electrónica {number} - {brand_name}</title>
  <style type="text/css">
    :root {{ color-scheme: light dark; supported-color-schemes: light dark; }}
    body, table, td, a {{ -webkit-text-size-adjust: 100%; -ms-text-size-adjust: 100%; }}
    table, td {{ mso-table-lspace: 0pt; mso-table-rspace: 0pt; }}
    img {{ -ms-interpolation-mode: bicubic; border: 0; height: auto; line-height: 100%; outline: none; text-decoration: none; }}
    body {{ margin: 0 !important; padding: 0 !important; width: 100% !important; background-color: #F4F9FD; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; color: #102F4B; }}
    @media (prefers-color-scheme: dark) {{
      body, .dark-outer {{ background-color: #0F1115 !important; color: #F1F5F9 !important; }}
      .dark-card {{ background-color: #181B20 !important; border-color: #2A303B !important; }}
      .dark-soft {{ background-color: #20242B !important; border-color: #2D3440 !important; }}
      .dark-text {{ color: #F8FAFC !important; }}
      .dark-muted {{ color: #94A3B8 !important; }}
      .dark-accent {{ color: #60A5FA !important; }}
    }}
    @media only screen and (max-width: 620px) {{
      .container {{ width: 100% !important; max-width: 100% !important; }}
      .mobile-pad {{ padding-left: 16px !important; padding-right: 16px !important; }}
      .stack-col {{ display: block !important; width: 100% !important; max-width: 100% !important; padding-bottom: 12px !important; text-align: left !important; }}
      .total-box {{ text-align: left !important; margin-top: 8px !important; }}
      .cta-btn {{ display: block !important; width: 100% !important; box-sizing: border-box !important; text-align: center !important; }}
    }}
  </style>
</head>
<body class="dark-outer" style="margin:0; padding:0; background-color:#F4F9FD;">
  <div style="display:none; max-height:0; overflow:hidden; mso-hide:all;">
    Factura Electrónica {number} por {escape(_format_cop(total_amount))} validada por la DIAN · Emitida por {company_name}.
  </div>
  <table role="presentation" class="dark-outer" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color:#F4F9FD;">
    <tr>
      <td align="center" style="padding: 20px 10px;">
        <table role="presentation" class="container dark-card" width="620" cellspacing="0" cellpadding="0" border="0" style="width:620px; max-width:620px; background-color:#FFFFFF; border:1px solid #D9ECFA; border-radius:20px; overflow:hidden;">
          <tr>
            <td class="mobile-pad dark-card" style="background-color:#FFFFFF; border-bottom:2px solid #246FC1; padding:20px 28px;">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0">
                <tr>
                  <td align="left" valign="middle">
                    <table role="presentation" cellspacing="0" cellpadding="0" border="0">
                      <tr>
                        <td style="width:40px; height:40px; text-align:center; vertical-align:middle;">
                          {logo_img_html}
                        </td>
                        <td style="padding-left:12px;">
                          <span class="dark-text" style="color:#102F4B; font-size:20px; font-weight:800; letter-spacing:0.5px; display:block; line-height:22px;">{brand_name}</span>
                          <span class="dark-muted" style="color:#526E85; font-size:11px; font-weight:600; display:block; line-height:14px;">Facturación Electrónica DIAN</span>
                        </td>
                      </tr>
                    </table>
                  </td>
                  <td align="right" valign="middle">
                    <span style="display:inline-block; background-color:#D8F5EB; color:#137959; font-size:11px; font-weight:700; padding:6px 12px; border-radius:999px;">
                      &#10003; Validada DIAN
                    </span>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td class="mobile-pad" style="padding:28px 28px 16px 28px;">
              <p style="margin:0; font-size:12px; font-weight:700; text-transform:uppercase; letter-spacing:0.6px; color:#246FC1;">
                Documento Electrónico Disponible
              </p>
              <h1 style="margin:6px 0 10px 0; font-size:22px; line-height:28px; font-weight:800; color:#102F4B;">
                Hola, {customer_name}
              </h1>
              <p style="margin:0; font-size:14px; line-height:22px; color:#526E85;">
                <strong style="color:#102F4B;">{company_name}</strong> (NIT {company_nit}) ha emitido y validado ante la DIAN su factura electrónica de venta. A continuación encontrará el resumen y los archivos adjuntos requeridos.
              </p>
            </td>
          </tr>
          <tr>
            <td class="mobile-pad" style="padding:8px 28px 18px 28px;">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color:#F8FCFF; border:1px solid #D9ECFA; border-radius:16px;">
                <tr>
                  <td style="padding:18px 20px;">
                    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0">
                      <tr>
                        <td class="stack-col" valign="top" width="55%">
                          <span style="display:block; font-size:11px; font-weight:700; text-transform:uppercase; letter-spacing:0.5px; color:#6C8398;">Factura Electrónica</span>
                          <span style="display:block; margin-top:4px; font-size:20px; font-weight:800; color:#102F4B;">{number}</span>
                          <span style="display:block; margin-top:4px; font-size:12px; color:#526E85;">Fecha de emisión: {date_label} · {payment_label}</span>
                        </td>
                        <td class="stack-col total-box" valign="top" align="right" width="45%">
                          <span style="display:block; font-size:11px; font-weight:700; text-transform:uppercase; letter-spacing:0.5px; color:#6C8398;">Total a pagar</span>
                          <span style="display:block; margin-top:4px; font-size:24px; font-weight:800; color:#246FC1;">{escape(_format_cop(total_amount))}</span>
                          <span style="display:block; margin-top:2px; font-size:11px; color:#178C68; font-weight:700;">COP · Impuestos incluidos</span>
                        </td>
                      </tr>
                    </table>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td class="mobile-pad" style="padding:0 28px 18px 28px;">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="border:1px solid #E4F0FA; border-radius:14px; overflow:hidden;">
                <tr>
                  <td style="background-color:#F8FCFF; padding:12px 18px; border-bottom:1px solid #E4F0FA;">
                    <span style="font-size:12px; font-weight:800; text-transform:uppercase; letter-spacing:0.5px; color:#102F4B;">Resumen de la factura</span>
                  </td>
                </tr>
                <tr>
                  <td style="padding:14px 18px;">
                    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="font-size:14px; color:#39566F;">
                      <tr>
                        <td style="padding:5px 0; font-weight:600;">Subtotal</td>
                        <td align="right" style="padding:5px 0; font-weight:700; color:#102F4B;">{escape(_format_cop(subtotal_gross))}</td>
                      </tr>
                      <tr>
                        <td style="padding:5px 0; font-weight:600;">Descuentos</td>
                        <td align="right" style="padding:5px 0; font-weight:700; color:#178C68;">{escape(discounts_str)}</td>
                      </tr>
                      {"".join(tax_html_parts)}
                      <tr>
                        <td colspan="2" style="padding-top:10px; border-top:1px solid #EEF6FC;"></td>
                      </tr>
                      <tr>
                        <td style="padding:4px 0; font-size:15px; font-weight:800; color:#102F4B;">Total factura</td>
                        <td align="right" style="padding:4px 0; font-size:18px; font-weight:800; color:#102F4B;">{escape(_format_cop(total_amount))}</td>
                      </tr>
                    </table>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td class="mobile-pad" align="center" style="padding:4px 28px 22px 28px;">
              <table role="presentation" cellspacing="0" cellpadding="0" border="0" width="100%">
                <tr>
                  <td align="center">
                    <a href="{safe_view_url}" class="cta-btn" style="display:inline-block; background-color:#246FC1; color:#FFFFFF; font-size:15px; font-weight:800; text-decoration:none; padding:14px 32px; border-radius:12px;">
                      Ver y descargar factura
                    </a>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td class="mobile-pad" style="padding:0 28px 24px 28px;">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color:#F8FCFF; border:1px solid #E4F0FA; border-radius:14px;">
                <tr>
                  <td style="padding:16px 18px;">
                    <p style="margin:0 0 8px 0; font-size:11px; font-weight:800; text-transform:uppercase; letter-spacing:0.5px; color:#6C8398;">
                      Archivos adjuntos en este correo
                    </p>
                    {att_html}
                    <p style="margin:12px 0 4px 0; font-size:11px; font-weight:800; text-transform:uppercase; letter-spacing:0.5px; color:#6C8398;">
                      CUFE (Código Único de Facturación Electrónica)
                    </p>
                    <p style="margin:0; font-family:'Courier New', Courier, monospace; font-size:11px; line-height:16px; word-break:break-all; color:#526E85;">
                      {cufe}
                    </p>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td class="mobile-pad" style="background-color:#F4F9FD; border-top:1px solid #E4F0FA; padding:18px 28px; text-align:center;">
              <p style="margin:0 0 6px 0; font-size:12px; color:#526E85;">
                Este documento electrónico fue validado ante la DIAN y enviado a través de <strong style="color:#102F4B;">{brand_name}</strong>.
              </p>
              <p style="margin:0; font-size:11px; color:#6C8398;">
                Por favor conserva el archivo XML para efectos fiscales y contables.
              </p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

    text_body = (
        f"Hola {invoice.customer_name or 'Cliente'},\n\n"
        f"{company.legal_name} (NIT {company.nit}) ha emitido la Factura Electrónica { _invoice_number(invoice) } "
        f"validada ante la DIAN.\n\n"
        f"Fecha: {date_label} ({payment_label})\n"
        f"Subtotal: {_format_cop(subtotal_gross)}\n"
        f"Descuentos: {discounts_str}\n"
        + "\n".join(tax_text_parts)
        + f"\nTotal factura: {_format_cop(total_amount)}\n\n"
        f"CUFE: {invoice.cufe or 'Disponible en el XML adjunto'}\n\n"
        f"Archivos adjuntos:\n{att_text}\n\n"
        f"Ver factura: {view_url}\n"
    )
    return html_body, text_body


def build_note_email_subject(note) -> str:
    """Genera el asunto DIAN oficial para Nota Crédito (91) o Nota Débito (92)."""
    company = note.company
    nit = "".join(ch for ch in str(company.nit or "") if ch.isdigit()) or str(company.nit or "")
    legal_name = " ".join(str(company.legal_name or "").split())
    number = _invoice_number(note)
    doc_code = "91" if note.note_type == "credit" else "92"
    brand = str(getattr(settings, "EMAIL_BRAND_NAME", "NUVVI") or "NUVVI").strip()
    if getattr(settings, "EMAIL_DIAN_SUBJECT_FORMAT", True):
        return f"{nit};{legal_name};{number};{doc_code};{brand}"
    label = "Nota Crédito Electrónica" if note.note_type == "credit" else "Nota Débito Electrónica"
    return f"{label} {number} - {legal_name} | {brand}"


def build_note_email_content(note, *, view_url: str = "", attachment_names: tuple[str, ...] = ()) -> tuple[str, str]:
    """Construye (html_body, text_body) responsivo y compatible con modo oscuro para Nota Crédito/Débito."""
    company = note.company
    is_credit = note.note_type == "credit"
    doc_label = "Nota Crédito Electrónica" if is_credit else "Nota Débito Electrónica"
    number = escape(_invoice_number(note))
    customer_name = escape(note.customer_name or "Cliente")
    company_name = escape(company.legal_name or "Emisor")
    company_nit = escape(str(company.nit or ""))
    brand_name = escape(str(getattr(settings, "EMAIL_BRAND_NAME", "NUVVI") or "NUVVI").strip())
    logo_url = escape(str(getattr(settings, "EMAIL_BRAND_LOGO_URL", "https://nuvvi.cloud/logo-favicon-nuvvi.png") or "").strip())

    if not view_url:
        base_front = str(getattr(settings, "FRONTEND_PUBLIC_URL", "https://nuvvi.cloud") or "https://nuvvi.cloud").rstrip("/")
        path = "notas-credito" if is_credit else "notas-debito"
        view_url = f"{base_front}/app/facturacion/{path}?note={note.pk}"
    safe_view_url = escape(view_url)

    issued_dt = note.validated_at or note.issued_at or timezone.now()
    local_dt = timezone.localtime(issued_dt) if timezone.is_aware(issued_dt) else issued_dt
    date_label = local_dt.strftime("%d/%m/%Y")
    total_amount = Decimal(str(note.total or 0))
    subtotal_gross = Decimal(str(note.subtotal_gross or note.subtotal_net or 0))
    cude = escape(note.cude or "Disponible en el XML adjunto")

    if attachment_names:
        att_html = "".join(f'<p style="margin:0 0 4px 0;font-size:13px;color:#102F4B;">• <strong>{escape(n)}</strong></p>' for n in attachment_names)
        att_text = "\n".join(f"  * {n}" for n in attachment_names)
    else:
        att_html = '<p style="margin:0 0 4px 0;font-size:13px;color:#526E85;">• Representación gráfica y documento electrónico disponibles en el portal.</p>'
        att_text = "  * Disponible en el portal."

    logo_img_html = (
        f'<img src="{logo_url}" alt="{brand_name}" width="40" height="40" style="display:block;width:40px;height:40px;border-radius:10px;object-fit:contain;" />'
        if logo_url
        else f'<span style="color:#246FC1;font-size:20px;font-weight:800;line-height:40px;">{brand_name[:1]}</span>'
    )

    html_body = f"""<!DOCTYPE html>
<html lang="es" xmlns="http://www.w3.org/1999/xhtml">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="color-scheme" content="light dark" />
  <meta name="supported-color-schemes" content="light dark" />
  <title>{doc_label} {number} - {brand_name}</title>
  <style type="text/css">
    :root {{ color-scheme: light dark; supported-color-schemes: light dark; }}
    body {{ margin:0 !important; padding:0 !important; width:100% !important; background-color:#F4F9FD; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif; color:#102F4B; }}
    @media (prefers-color-scheme: dark) {{
      body, .dark-outer {{ background-color:#0F1115 !important; color:#F1F5F9 !important; }}
      .dark-card {{ background-color:#181B20 !important; border-color:#2A303B !important; }}
      .dark-soft {{ background-color:#20242B !important; border-color:#2D3440 !important; }}
      .dark-text {{ color:#F8FAFC !important; }}
      .dark-muted {{ color:#94A3B8 !important; }}
    }}
  </style>
</head>
<body class="dark-outer" style="margin:0;padding:0;background-color:#F4F9FD;">
  <table role="presentation" class="dark-outer" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color:#F4F9FD;">
    <tr>
      <td align="center" style="padding:20px 10px;">
        <table role="presentation" class="dark-card" width="620" cellspacing="0" cellpadding="0" border="0" style="width:620px;max-width:620px;background-color:#FFFFFF;border:1px solid #D9ECFA;border-radius:20px;overflow:hidden;">
          <tr>
            <td class="dark-card" style="background-color:#FFFFFF;border-bottom:2px solid #246FC1;padding:20px 28px;">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0">
                <tr>
                  <td align="left" valign="middle">
                    <table role="presentation" cellspacing="0" cellpadding="0" border="0">
                      <tr>
                        <td style="width:40px;height:40px;">{logo_img_html}</td>
                        <td style="padding-left:12px;">
                          <span class="dark-text" style="color:#102F4B;font-size:20px;font-weight:800;display:block;line-height:22px;">{brand_name}</span>
                          <span class="dark-muted" style="color:#526E85;font-size:11px;font-weight:600;display:block;line-height:14px;">{doc_label} DIAN</span>
                        </td>
                      </tr>
                    </table>
                  </td>
                  <td align="right" valign="middle">
                    <span style="display:inline-block;background-color:#D8F5EB;color:#137959;font-size:11px;font-weight:700;padding:6px 12px;border-radius:999px;">&#10003; Validada DIAN</span>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:26px 28px 14px 28px;">
              <h1 class="dark-text" style="margin:0 0 8px 0;font-size:21px;font-weight:800;color:#102F4B;">Hola, {customer_name}</h1>
              <p class="dark-muted" style="margin:0;font-size:14px;line-height:22px;color:#526E85;">
                <strong class="dark-text" style="color:#102F4B;">{company_name}</strong> (NIT {company_nit}) ha emitido y validado ante la DIAN la {doc_label.lower()} <strong>{number}</strong> asociada a la factura <strong>{escape(note.source_invoice_number)}</strong>.
              </p>
            </td>
          </tr>
          <tr>
            <td style="padding:0 28px 18px 28px;">
              <table role="presentation" class="dark-soft" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color:#F8FCFF;border:1px solid #D9ECFA;border-radius:16px;">
                <tr>
                  <td style="padding:16px 20px;">
                    <p style="margin:0 0 6px 0;font-size:11px;font-weight:700;text-transform:uppercase;color:#6C8398;">{doc_label}</p>
                    <p class="dark-text" style="margin:0 0 4px 0;font-size:20px;font-weight:800;color:#102F4B;">{number} · {escape(_format_cop(total_amount))}</p>
                    <p class="dark-muted" style="margin:0;font-size:12px;color:#526E85;">Fecha: {date_label} · Motivo ({escape(note.correction_code)}): {escape(note.correction_name)}</p>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td align="center" style="padding:4px 28px 20px 28px;">
              <a href="{safe_view_url}" style="display:inline-block;background-color:#246FC1;color:#FFFFFF;font-size:15px;font-weight:800;text-decoration:none;padding:13px 30px;border-radius:12px;">Ver y descargar documento</a>
            </td>
          </tr>
          <tr>
            <td style="padding:0 28px 22px 28px;">
              <table role="presentation" class="dark-soft" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color:#F8FCFF;border:1px solid #E4F0FA;border-radius:14px;">
                <tr>
                  <td style="padding:14px 18px;">
                    <p style="margin:0 0 6px 0;font-size:11px;font-weight:800;text-transform:uppercase;color:#6C8398;">Archivos adjuntos</p>
                    {att_html}
                    <p style="margin:10px 0 4px 0;font-size:11px;font-weight:800;text-transform:uppercase;color:#6C8398;">CUDE</p>
                    <p style="margin:0;font-family:'Courier New',monospace;font-size:11px;word-break:break-all;color:#526E85;">{cude}</p>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

    text_body = (
        f"Hola {note.customer_name or 'Cliente'},\n\n"
        f"{company.legal_name} (NIT {company.nit}) ha emitido la {doc_label} {_invoice_number(note)} "
        f"asociada a la factura {note.source_invoice_number}.\n"
        f"Motivo ({note.correction_code}): {note.correction_name}\n"
        f"Subtotal: {_format_cop(subtotal_gross)}\n"
        f"Total: {_format_cop(total_amount)}\n"
        f"CUDE: {note.cude or 'Disponible en el XML adjunto'}\n\n"
        f"Archivos adjuntos:\n{att_text}\n\n"
        f"Ver documento: {view_url}\n"
    )
    return html_body, text_body
