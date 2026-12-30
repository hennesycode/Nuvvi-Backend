from __future__ import annotations

import html
from decimal import Decimal

from zoneinfo import ZoneInfo

from apps.receivables.models import CustomerPayment

BOGOTA_TZ = ZoneInfo("America/Bogota")


def _fmt_cop(val: Decimal) -> str:
    return f"$ {val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def render_collection_receipt_html(payment: CustomerPayment) -> str:
    """Genera comprobante de recaudo claramente diferenciado de una factura electrónica."""
    app = payment.applications.select_related("account").first()
    account = app.account if app else None
    is_reversed = payment.status == CustomerPayment.STATUS_REVERSED
    rev_when = (
        f" · {payment.reversed_at.astimezone(BOGOTA_TZ).strftime('%d/%m/%Y %H:%M')}"
        if payment.reversed_at
        else ""
    )
    rev_banner = (
        f"<div style='background:#FFF5F6;border:1.5px solid #E58C9A;color:#9B2C3F;padding:10px 14px;"
        f"border-radius:8px;margin:14px 0;font-weight:700;'>"
        f"PAGO REVERSADO{rev_when} · Motivo: {html.escape(payment.reversal_reason or 'Sin motivo registrado')}</div>"
        if is_reversed
        else ""
    )
    balance_line = (
        f"<tr><td style='color:#526E85'>Saldo pendiente actual de la factura</td>"
        f"<td style='text-align:right;font-weight:700'>{_fmt_cop(account.balance_due)}</td></tr>"
        if account
        else ""
    )
    invoice_ref = html.escape(account.source_number if account else "—")
    return (
        "<!DOCTYPE html><html lang='es'><head><meta charset='utf-8'>"
        f"<title>Comprobante de recaudo {html.escape(payment.receipt_number)}</title>"
        "<style>"
        "body{font-family:Inter,Arial,sans-serif;color:#102F4B;padding:32px;max-width:720px;margin:0 auto;}"
        ".card{border:1px solid #D9ECFA;border-radius:14px;padding:24px;}"
        ".badge{display:inline-block;background:#EAF4FE;color:#1D74C5;font-size:11px;font-weight:700;"
        "padding:4px 10px;border-radius:999px;text-transform:uppercase;letter-spacing:.04em;}"
        ".notice{margin-top:16px;padding:10px 12px;border-radius:8px;background:#F8FCFF;"
        "border:1px solid #D9ECFA;font-size:11px;color:#526E85;}"
        "table{width:100%;border-collapse:collapse;margin-top:16px;font-size:13px;}"
        "td{padding:9px 4px;border-bottom:1px solid #EFF6FC;}"
        ".amount{font-size:26px;font-weight:800;color:#178C68;margin:10px 0 0;}"
        "@media print{body{padding:0;}.card{border:none;}}"
        "</style></head><body>"
        "<div class='card'>"
        "<div style='display:flex;justify-content:space-between;align-items:flex-start;gap:16px;'>"
        "<div>"
        "<div style='display:flex;align-items:center;gap:8px;margin-bottom:8px;'>"
        "<svg width='26' height='26' viewBox='0 0 32 32' xmlns='http://www.w3.org/2000/svg' aria-hidden='true'>"
        "<rect width='32' height='32' rx='8' fill='#1D74C5'/>"
        "<path d='M9 22V10l7 12V10l7 12' stroke='#FFFFFF' stroke-width='2.6' stroke-linecap='round' stroke-linejoin='round' fill='none'/>"
        "</svg>"
        "<span style='font-size:15px;font-weight:800;letter-spacing:.03em;color:#102F4B;'>NUVVI</span>"
        "</div>"
        "<span class='badge'>Comprobante de recaudo · No es factura electrónica</span>"
        f"<h1 style='margin:10px 0 4px;font-size:20px;'>{html.escape(payment.company.legal_name)}</h1>"
        f"<p style='margin:0;font-size:12px;color:#526E85;'>NIT {html.escape(payment.company.nit)}</p></div>"
        f"<div style='text-align:right;'><p style='margin:0;font-size:11px;color:#526E85;'>COMPROBANTE N.º</p>"
        f"<p style='margin:2px 0 0;font-size:18px;font-weight:800;'>{html.escape(payment.receipt_number)}</p>"
        f"<p style='margin:4px 0 0;font-size:12px;color:#526E85;'>Fecha de pago: {payment.payment_date.strftime('%d/%m/%Y')}</p></div>"
        "</div>"
        f"{rev_banner}"
        "<div style='margin-top:18px;padding:16px;border-radius:10px;background:#F4FBF8;border:1px solid #C6EEDF;'>"
        "<p style='margin:0;font-size:11px;font-weight:700;color:#526E85;text-transform:uppercase;'>Valor recaudado</p>"
        f"<p class='amount'>{_fmt_cop(payment.amount)}</p>"
        "</div>"
        "<table>"
        f"<tr><td style='color:#526E85'>Cliente</td><td style='text-align:right;font-weight:700'>{html.escape(payment.customer_name)}</td></tr>"
        f"<tr><td style='color:#526E85'>Documento cliente</td><td style='text-align:right'>{html.escape(payment.customer_dni or '—')}</td></tr>"
        f"<tr><td style='color:#526E85'>Factura de referencia</td><td style='text-align:right;font-weight:700'>{invoice_ref}</td></tr>"
        f"<tr><td style='color:#526E85'>Medio de pago</td><td style='text-align:right'>{html.escape(payment.means_payment_name)}</td></tr>"
        f"<tr><td style='color:#526E85'>Referencia bancaria / soporte</td><td style='text-align:right'>{html.escape(payment.reference or '—')}</td></tr>"
        f"<tr><td style='color:#526E85'>Estado del recaudo</td><td style='text-align:right;font-weight:700'>"
        f"{'Reversado' if is_reversed else 'Aplicado'}</td></tr>"
        f"{balance_line}"
        "</table>"
        + (f"<p style='font-size:12px;color:#526E85;margin-top:14px;'><strong>Observaciones:</strong> {html.escape(payment.notes)}</p>" if payment.notes else "")
        + "<div class='notice'><strong>Aviso importante:</strong> Este documento es un comprobante interno de recaudo "
        "y soporte contable de abono a cartera. <strong>No constituye factura electrónica de venta</strong> ni documento "
        "equivalente fiscal ante la DIAN.</div>"
        "</div></body></html>"
    )


def render_collection_receipt_bytes(payment: CustomerPayment) -> tuple[bytes, str, str]:
    """Devuelve (bytes, content_type, extension): PDF binario si Playwright está disponible, sino HTML imprimible."""
    html_text = render_collection_receipt_html(payment)
    try:
        from apps.invoicing.pdf_renderer import render_html_to_pdf

        pdf_bytes = render_html_to_pdf(html_text)
        if pdf_bytes and pdf_bytes.startswith(b"%PDF"):
            return pdf_bytes, "application/pdf", "pdf"
    except Exception:
        pass
    return html_text.encode("utf-8"), "text/html; charset=utf-8", "html"
