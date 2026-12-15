"""Motor propio de renderizado PDF (Playwright + Chromium) en formato Carta."""
from __future__ import annotations

from .pdf_templates import TEMPLATE_VERSION, build_invoice_pdf_html, build_note_pdf_html


class PdfRenderError(Exception):
    pass


def render_html_to_pdf(html: str) -> bytes:
    """Convierte HTML5/CSS a PDF formato Carta usando Playwright + Chromium."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise PdfRenderError(
            "Playwright no está instalado en el servidor para generar el PDF."
        ) from exc

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            try:
                page = browser.new_page()
                page.set_content(html, wait_until="load")
                pdf_bytes = page.pdf(
                    format="Letter",
                    print_background=True,
                    margin={"top": "10mm", "right": "11mm", "bottom": "10mm", "left": "11mm"},
                )
            finally:
                browser.close()
    except Exception as exc:
        raise PdfRenderError(f"Error al renderizar PDF con Chromium: {exc}") from exc

    if not pdf_bytes or not pdf_bytes.startswith(b"%PDF"):
        raise PdfRenderError("Chromium no devolvió un archivo PDF válido.")
    return pdf_bytes


def render_invoice_pdf(invoice, *, attempt=None) -> tuple[bytes, str]:
    """Genera los bytes del PDF en formato Carta usando HTML5/CSS y Chromium."""
    return render_html_to_pdf(build_invoice_pdf_html(invoice, attempt=attempt)), TEMPLATE_VERSION


def render_note_pdf(note, *, attempt=None) -> tuple[bytes, str]:
    """Genera los bytes del PDF en formato Carta para Nota Crédito o Nota Débito."""
    return render_html_to_pdf(build_note_pdf_html(note, attempt=attempt)), TEMPLATE_VERSION
