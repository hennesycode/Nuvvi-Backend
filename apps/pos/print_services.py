from __future__ import annotations

from decimal import Decimal
from html import escape
from typing import Any

from django.conf import settings

from apps.invoicing.email_providers import EmailAttachment, EmailMessagePayload, get_email_provider
from apps.invoicing.pdf_templates import _qr_markup

from .models import PosConfig, PosRefund, PosReturn, PosSale, PosSalePayment, PosShift
from .services import PosError, get_or_create_pos_config


def _cop(val: Decimal | str | int | float) -> str:
    n = int(round(float(val or 0)))
    return f"$ {n:,}".replace(",", ".")


def _paper_css(paper_size: str, margin_mm: int, font_px: int) -> str:
    m = max(2, min(15, int(margin_mm or 4)))
    f = max(9, min(14, int(font_px or 11)))
    if paper_size == PosConfig.PAPER_58MM:
        width = "54mm"
        page_rule = "@page { size: 58mm auto; margin: 2mm; }"
    elif paper_size == PosConfig.PAPER_LETTER:
        width = "185mm"
        page_rule = "@page { size: letter; margin: 12mm; }"
    else:
        width = "74mm"
        page_rule = "@page { size: 80mm auto; margin: 3mm; }"

    return f"""
    {page_rule}
    * {{ box-sizing: border-box; }}
    body {{
        margin: 0 auto;
        padding: {m}mm;
        width: {width};
        max-width: 100%;
        font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif;
        font-size: {f}px;
        color: #111827;
        background: #ffffff;
        line-height: 1.35;
    }}
    .center {{ text-align: center; }}
    .bold {{ font-weight: 700; }}
    .muted {{ color: #4B5563; font-size: {max(8, f - 1)}px; }}
    .divider {{ border-top: 1px dashed #9CA3AF; margin: 6px 0; }}
    .warn-box {{
        border: 1.5px solid #B45309;
        background: #FFFBEB;
        color: #92400E;
        padding: 6px;
        border-radius: 4px;
        text-align: center;
        font-weight: 700;
        margin: 6px 0;
        font-size: {max(9, f - 1)}px;
    }}
    .doc-title {{
        font-weight: 800;
        font-size: {f + 1}px;
        letter-spacing: 0.02em;
        margin: 4px 0;
        text-transform: uppercase;
    }}
    table {{ width: 100%; border-collapse: collapse; margin: 4px 0; }}
    th {{ text-align: left; border-bottom: 1px solid #D1D5DB; padding: 3px 0; font-size: {max(8, f - 1)}px; }}
    td {{ padding: 3px 0; vertical-align: top; }}
    .num {{ text-align: right; white-space: nowrap; }}
    .row {{ display: flex; justify-content: space-between; gap: 6px; margin: 2px 0; }}
    .total-row {{ font-size: {f + 3}px; font-weight: 800; margin-top: 4px; }}
    .qr-wrap {{ display: flex; justify-content: center; margin: 8px 0 4px; }}
    .qr-wrap svg, .qr-img {{ width: 110px; height: 110px; }}
    .cude {{ word-break: break-all; font-family: monospace; font-size: {max(7, f - 3)}px; color: #374151; }}
    @media print {{
        body {{ width: 100%; padding: 0; }}
    }}
    """


def build_pos_sale_receipt_html(
    sale: PosSale,
    *,
    paper_size: str | None = None,
    pos_config: PosConfig | None = None,
) -> str:
    cfg = pos_config or get_or_create_pos_config(sale.company)
    paper = paper_size or cfg.print_paper_size or PosConfig.PAPER_80MM
    is_accepted = sale.fiscal_status == PosSale.FISCAL_ACCEPTED
    is_fev = sale.document_mode == PosConfig.DOC_MODE_FEV

    trade_name = cfg.print_trade_name or sale.company.trade_name or sale.company.legal_name
    address = cfg.print_address or sale.establishment.address or sale.company.address or ""
    contact = cfg.print_contact_info or sale.establishment.phone or sale.company.phone or ""
    footer_msg = cfg.print_footer_message or "¡Gracias por tu compra!"

    if is_accepted:
        doc_heading = "FACTURA ELECTRÓNICA DE VENTA" if is_fev else "DOCUMENTO EQUIVALENTE ELECTRÓNICO P.O.S."
        status_banner = ""
    else:
        doc_heading = "CONSTANCIA COMERCIAL DE VENTA POS"
        status_banner = (
            '<div class="warn-box">COMPROBANTE COMERCIAL · PENDIENTE DE VALIDACIÓN DIAN<br/>'
            "Este documento no reemplaza el documento electrónico autorizado.</div>"
        )

    cashier_name = (
        f"{getattr(sale.cashier, 'first_name', '')} {getattr(sale.cashier, 'last_name', '')}".strip()
        or getattr(sale.cashier, "email", "Cajero")
    )
    dt_str = (sale.confirmed_at or sale.created_at).strftime("%d/%m/%Y %H:%M")

    lines_html = "".join(
        f"""
        <tr>
            <td>
                <div class="bold">{escape(l.product_name)}</div>
                {f'<div class="muted">{escape(l.variant_sku)}</div>' if l.variant_sku else ''}
            </td>
            <td class="num">{escape(str(l.quantity).rstrip("0").rstrip(".") or "1")}</td>
            <td class="num">{escape(_cop(l.total))}</td>
        </tr>
        """
        for l in sale.lines.all()
    )

    payments_html = ""
    if cfg.print_show_payment_methods:
        pay_rows = "".join(
            f'<div class="row"><span>{escape(p.payment_method_name)}</span><span>{escape(_cop(p.received_amount))}</span></div>'
            for p in sale.payments.filter(status=PosSalePayment.STATUS_REGISTERED)
        )
        if pay_rows:
            payments_html = f'<div class="divider"></div>{pay_rows}'
            if sale.change_total and sale.change_total > 0:
                payments_html += f'<div class="row bold"><span>Cambio</span><span>{escape(_cop(sale.change_total))}</span></div>'

    fiscal_block = ""
    if is_accepted and sale.cude:
        qr_svg = _qr_markup(sale.qr_url or sale.cude, sale.qr_data or "")
        id_label = "CUFE" if is_fev else "CUDE"
        fiscal_block = f"""
        <div class="divider"></div>
        <div class="qr-wrap">{qr_svg}</div>
        <div class="cude"><strong>{id_label}:</strong> {escape(sale.cude)}</div>
        """

    res_num = sale.register.resolution_number or (cfg.fev_resolution_number if is_fev else cfg.pos_resolution_number)
    res_html = f'<div class="muted center">Resolución DIAN: {escape(res_num)}</div>' if res_num else ""

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8" />
<title>{escape(sale.fiscal_number or sale.sale_number or "Comprobante POS")}</title>
<style>{_paper_css(paper, cfg.print_margin_mm, cfg.print_font_size_px)}</style>
</head>
<body>
  <div class="center">
    <div class="bold" style="font-size:1.15em;">{escape(trade_name)}</div>
    <div class="muted">NIT: {escape(sale.company.nit)}</div>
    {f'<div class="muted">{escape(sale.establishment.name)} · {escape(address)}</div>' if address else ''}
    {f'<div class="muted">{escape(contact)}</div>' if contact else ''}
    <div class="doc-title">{doc_heading}</div>
  </div>
  {status_banner}
  <div class="divider"></div>
  <div class="row"><span>Consecutivo:</span><span class="bold">{escape(sale.fiscal_number or sale.sale_number)}</span></div>
  <div class="row"><span>Ref. interna:</span><span>{escape(sale.sale_number)}</span></div>
  <div class="row"><span>Fecha:</span><span>{escape(dt_str)}</span></div>
  <div class="row"><span>Caja:</span><span>{escape(sale.register.name)}</span></div>
  {f'<div class="row"><span>Cajero:</span><span>{escape(cashier_name)}</span></div>' if cfg.print_show_cashier else ''}
  <div class="row"><span>Cliente:</span><span>{escape(sale.customer_name)} ({escape(sale.customer_dni)})</span></div>
  <div class="divider"></div>
  <table>
    <thead><tr><th>Producto</th><th class="num">Cant.</th><th class="num">Valor</th></tr></thead>
    <tbody>{lines_html}</tbody>
  </table>
  <div class="divider"></div>
  <div class="row"><span>Subtotal neto</span><span>{escape(_cop(sale.subtotal_net))}</span></div>
  {f'<div class="row"><span>Descuento</span><span>-{escape(_cop(sale.discount_total))}</span></div>' if sale.discount_total > 0 else ''}
  <div class="row"><span>Impuestos</span><span>{escape(_cop(sale.tax_total))}</span></div>
  <div class="row total-row"><span>TOTAL</span><span>{escape(_cop(sale.total))}</span></div>
  {payments_html}
  {fiscal_block}
  <div class="divider"></div>
  {res_html}
  <div class="muted center">Software: {escape(cfg.software_name or "NUVVI POS")} · {escape(cfg.software_company_name or "NUVVI")}</div>
  <div class="center bold" style="margin-top:4px;">{escape(footer_msg)}</div>
  <div class="muted center" style="margin-top:2px;">Generado con NUVVI</div>
</body>
</html>"""


def build_pos_return_receipt_html(pos_return: PosReturn, *, paper_size: str | None = None) -> str:
    cfg = get_or_create_pos_config(pos_return.company)
    paper = paper_size or cfg.print_paper_size or PosConfig.PAPER_80MM
    is_accepted = pos_return.fiscal_status == PosSale.FISCAL_ACCEPTED
    is_debit = pos_return.note_kind == PosReturn.NOTE_DEBIT
    title = (
        ("NOTA DÉBITO POS ELECTRÓNICA" if is_debit else "NOTA CRÉDITO POS ELECTRÓNICA")
        if is_accepted
        else "CONSTANCIA DE DEVOLUCIÓN / AJUSTE POS"
    )
    lines_html = "".join(
        f'<tr><td>{escape(l.product_name)}</td><td class="num">{escape(str(l.quantity).rstrip("0").rstrip(".") or "1")}</td><td class="num">{escape(_cop(l.total))}</td></tr>'
        for l in pos_return.lines.all()
    )
    refunds_html = "".join(
        f'<div class="row"><span>Reintegro {escape(r.payment_method_name)}</span><span>{escape(_cop(r.amount))}</span></div>'
        for r in pos_return.refunds.exclude(status=PosRefund.STATUS_REVERSED)
    )
    qr_block = ""
    if is_accepted and pos_return.cude:
        qr_block = f'<div class="divider"></div><div class="qr-wrap">{_qr_markup(pos_return.qr_url or pos_return.cude, "")}</div><div class="cude"><strong>CUDE:</strong> {escape(pos_return.cude)}</div>'

    return f"""<!DOCTYPE html>
<html lang="es">
<head><meta charset="utf-8" /><title>{escape(pos_return.fiscal_number or pos_return.return_number)}</title>
<style>{_paper_css(paper, cfg.print_margin_mm, cfg.print_font_size_px)}</style></head>
<body>
  <div class="center">
    <div class="bold">{escape(cfg.print_trade_name or pos_return.company.legal_name)}</div>
    <div class="muted">NIT: {escape(pos_return.company.nit)}</div>
    <div class="doc-title">{title}</div>
  </div>
  {'' if is_accepted else '<div class="warn-box">PENDIENTE DE VALIDACIÓN DIAN</div>'}
  <div class="divider"></div>
  <div class="row"><span>Comprobante:</span><span class="bold">{escape(pos_return.fiscal_number or pos_return.return_number)}</span></div>
  <div class="row"><span>Doc. Original:</span><span>{escape(pos_return.original_fiscal_number or pos_return.original_sale.sale_number)}</span></div>
  <div class="row"><span>Operación:</span><span>{escape(pos_return.get_operation_kind_display())}</span></div>
  <div class="divider"></div>
  <table><thead><tr><th>Producto</th><th class="num">Cant.</th><th class="num">Valor</th></tr></thead><tbody>{lines_html}</tbody></table>
  <div class="divider"></div>
  <div class="row total-row"><span>TOTAL AJUSTE</span><span>{escape(_cop(pos_return.total))}</span></div>
  {refunds_html}
  {qr_block}
  <div class="divider"></div>
  <div class="muted center">Generado con NUVVI</div>
</body>
</html>"""


def render_pos_receipt_pdf(html: str, *, paper_size: str = PosConfig.PAPER_80MM) -> bytes:
    """Renderiza recibo 58mm, 80mm o Carta a PDF válido usando Playwright + Chromium."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise PosError("Playwright no está instalado en el servidor para generar el PDF.", code="pdf_unavailable") from exc

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        try:
            page = browser.new_page()
            page.set_content(html, wait_until="load")
            if paper_size == PosConfig.PAPER_LETTER:
                pdf_bytes = page.pdf(
                    format="Letter",
                    print_background=True,
                    margin={"top": "10mm", "right": "10mm", "bottom": "10mm", "left": "10mm"},
                )
            elif paper_size == PosConfig.PAPER_58MM:
                pdf_bytes = page.pdf(
                    width="58mm",
                    height="240mm",
                    print_background=True,
                    margin={"top": "2mm", "right": "2mm", "bottom": "2mm", "left": "2mm"},
                )
            else:
                pdf_bytes = page.pdf(
                    width="80mm",
                    height="260mm",
                    print_background=True,
                    margin={"top": "3mm", "right": "3mm", "bottom": "3mm", "left": "3mm"},
                )
        finally:
            browser.close()

    if not pdf_bytes or not pdf_bytes.startswith(b"%PDF"):
        raise PosError("No se pudo generar un PDF válido del comprobante.", code="pdf_invalid")
    return pdf_bytes


def send_pos_sale_receipt_email(sale: PosSale, *, to_email: str, paper_size: str | None = None) -> dict[str, Any]:
    recipient = (to_email or "").strip()
    if not recipient or "@" not in recipient:
        raise PosError("Ingresa un correo electrónico válido para enviar el comprobante.", code="invalid_email")

    cfg = get_or_create_pos_config(sale.company)
    paper = paper_size or cfg.print_paper_size or PosConfig.PAPER_80MM
    html = build_pos_sale_receipt_html(sale, paper_size=paper, pos_config=cfg)
    pdf_bytes = render_pos_receipt_pdf(html, paper_size=paper)
    doc_name = sale.fiscal_number or sale.sale_number or str(sale.id)[:8]

    provider = get_email_provider()
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "") or "facturacion@nuvvi.cloud"
    message_id = provider.send(
        EmailMessagePayload(
            to=[recipient],
            subject=f"Comprobante POS {doc_name} - {sale.company.legal_name}",
            html_body=html,
            text_body=f"Comprobante POS {doc_name} emitido por {sale.company.legal_name}.",
            from_email=from_email,
            from_name=sale.company.legal_name or "NUVVI",
            attachments=(
                EmailAttachment(
                    filename=f"{doc_name}.pdf",
                    content=pdf_bytes,
                    mime_type="application/pdf",
                ),
            ),
        )
    )
    return {"sent": True, "provider": provider.name, "message_id": message_id}


def build_shift_close_receipt_html(shift: PosShift, *, paper_size: str | None = None) -> str:
    """Comprobante interno de cierre de caja (58mm, 80mm o Carta). No es documento fiscal DIAN."""
    from .services import reconcile_shift_cash

    cfg = get_or_create_pos_config(shift.company)
    paper = paper_size or cfg.print_paper_size or PosConfig.PAPER_80MM
    recon = reconcile_shift_cash(shift)
    cashier_name = (
        f"{getattr(shift.cashier, 'first_name', '')} {getattr(shift.cashier, 'last_name', '')}".strip()
        or getattr(shift.cashier, "email", "Cajero")
    )
    opened_str = shift.opened_at.strftime("%d/%m/%Y %H:%M")
    closed_str = shift.closed_at.strftime("%d/%m/%Y %H:%M") if shift.closed_at else "Turno abierto"

    pay_rows = []
    for label, cat in [
        ("Efectivo (neto)", "cash"),
        ("Tarjetas", "card"),
        ("Transferencias / Billeteras", "transfer"),
        ("Otros medios", "other"),
    ]:
        from django.db.models import Sum

        amt = (
            shift.payments.filter(status=PosSalePayment.STATUS_REGISTERED, category=cat).aggregate(t=Sum("applied_amount"))["t"]
            or Decimal("0.00")
        )
        pay_rows.append(f'<div class="row"><span>{escape(label)}</span><span>{escape(_cop(amt))}</span></div>')

    diff = shift.cash_difference if shift.cash_difference is not None else Decimal("0.00")
    diff_label = "Cuadrado" if diff == 0 else ("Sobrante" if diff > 0 else "Faltante")
    auth_email = getattr(shift.authorized_by, "email", "") if shift.authorized_by_id else ""

    return f"""<!DOCTYPE html>
<html lang="es">
<head><meta charset="utf-8" /><title>Cierre {escape(shift.shift_number or str(shift.id)[:8])}</title>
<style>{_paper_css(paper, cfg.print_margin_mm, cfg.print_font_size_px)}</style></head>
<body>
  <div class="center">
    <div class="bold">{escape(cfg.print_trade_name or shift.company.legal_name)}</div>
    <div class="muted">NIT: {escape(shift.company.nit)}</div>
    <div class="muted">{escape(shift.register.establishment.name)} · {escape(shift.register.name)}</div>
    <div class="doc-title">COMPROBANTE INTERNO DE CIERRE DE CAJA</div>
  </div>
  <div class="warn-box">DOCUMENTO OPERATIVO INTERNO · NO EQUIVALE A DOCUMENTO FISCAL DIAN</div>
  <div class="divider"></div>
  <div class="row"><span>Turno:</span><span class="bold">{escape(shift.shift_number or str(shift.id)[:8])}</span></div>
  <div class="row"><span>Cajero:</span><span>{escape(cashier_name)}</span></div>
  <div class="row"><span>Apertura:</span><span>{escape(opened_str)}</span></div>
  <div class="row"><span>Cierre:</span><span>{escape(closed_str)}</span></div>
  <div class="divider"></div>
  <div class="bold">Resumen por medios de pago</div>
  {''.join(pay_rows)}
  <div class="divider"></div>
  <div class="bold">Conciliación de efectivo físico</div>
  <div class="row"><span>Fondo inicial</span><span>{escape(_cop(recon["opening_cash_amount"]))}</span></div>
  <div class="row"><span>+ Ventas en efectivo</span><span>{escape(_cop(recon["cash_sales_net"]))}</span></div>
  <div class="row"><span>+ Ingresos / Ajustes (+)</span><span>{escape(_cop(recon["cash_in"] + recon["adj_in"]))}</span></div>
  <div class="row"><span>- Retiros / Entregas</span><span>-{escape(_cop(recon["cash_out"] + recon["security_drop"] + recon["adj_out"] + recon["handover"]))}</span></div>
  <div class="row"><span>- Devoluciones en efectivo</span><span>-{escape(_cop(recon["cash_refunds"]))}</span></div>
  <div class="row bold"><span>Efectivo esperado</span><span>{escape(_cop(recon["reconstructed_expected_cash"]))}</span></div>
  <div class="row bold"><span>Efectivo contado</span><span>{escape(_cop(shift.counted_cash_amount or 0))}</span></div>
  <div class="row total-row"><span>Diferencia ({diff_label})</span><span>{escape(_cop(diff))}</span></div>
  {f'<div class="divider"></div><div class="row"><span>Entregado</span><span>{escape(_cop(shift.cash_delivered_amount))}</span></div><div class="row"><span>En caja / Base sig.</span><span>{escape(_cop(shift.cash_kept_in_drawer))} / {escape(_cop(shift.next_shift_base_amount))}</span></div>' if (shift.cash_delivered_amount > 0 or shift.cash_kept_in_drawer > 0) else ''}
  {f'<div class="muted">Obs. diferencia: {escape(shift.difference_reason)}</div>' if shift.difference_reason else ''}
  {f'<div class="muted">Autorizado por: {escape(auth_email)}</div>' if auth_email else ''}
  {f'<div class="warn-box">Docs. fiscales pendientes al cierre: {shift.pending_fiscal_count_at_close}</div>' if shift.pending_fiscal_count_at_close > 0 else ''}
  <div class="divider"></div>
  <div class="muted center">Generado con NUVVI</div>
</body>
</html>"""
