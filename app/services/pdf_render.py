from __future__ import annotations

import math
import tempfile
from pathlib import Path

import fitz  # PyMuPDF
from playwright.sync_api import sync_playwright


PAGE_WIDTH_PX = 794  # 210mm at 96dpi
MARGIN_X_PX = 30  # 8mm at 96dpi
MARGIN_Y_PX = 38  # 10mm at 96dpi

# The exported image's own final width. Raster text at PAGE_WIDTH_PX's own
# 1x size (794px) genuinely doesn't have enough pixels per (especially
# dense, CJK) glyph to look crisp no matter how it's anti-aliased -- unlike
# a PDF's vector text, a screenshot's sharpness is capped by its actual
# pixel count, full stop. 2x trades a physically bigger image (when opened
# at 100%) for real, not just smoothed-over, extra detail -- confirmed by
# the user as the preferred tradeoff over staying small and soft.
IMAGE_OUTPUT_SCALE = 2

# The dossier's stock cards can embed a live K-line chart (same chart-core.js
# module graph 专业看盘 uses), which only works with real ES module imports
# resolving real relative paths -- page.set_content()'s HTML has no origin
# for those to resolve against. Writing the HTML to a temp file *inside*
# static/ and navigating there with file:// gives "js/chart-core.js" etc a
# real location to resolve relative to, without vendoring/bundling anything.
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def _render_ready_page(playwright, browser, html: str, *, device_scale_factor: float = 1):
    """Shared setup for both export formats: write the self-contained HTML
    to a real file:// location (so its relative-path ES module imports
    resolve, see STATIC_DIR's own comment above) and wait for it to be
    fully ready to capture. Caller owns the returned page and must close
    it; the temp file is already cleaned up by the time this returns."""
    page = browser.new_page(
        viewport={"width": PAGE_WIDTH_PX - 2 * MARGIN_X_PX, "height": 1080},
        device_scale_factor=device_scale_factor,
    )
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".html", dir=STATIC_DIR, delete=False, encoding="utf-8"
    ) as handle:
        handle.write(html)
        tmp_path = Path(handle.name)
    try:
        page.goto(f"file://{tmp_path}", wait_until="networkidle")
        # Charts (if any) render async -- see dossier-charts.js's own
        # comment on why two rAFs, not just networkidle, are needed
        # before a chart's canvas has actually painted. Resolves
        # immediately (0 == 0) on exports with no chart cards.
        page.wait_for_function(
            """() => document.querySelectorAll('[data-stock-chart]').length ===
                document.querySelectorAll('[data-stock-chart][data-chart-ready]').length""",
            timeout=15000,
        )
    finally:
        tmp_path.unlink(missing_ok=True)
    return page


def render_html_to_pdf(html: str) -> bytes:
    """Render a self-contained HTML document to a single continuous (unpaginated) PDF page.

    That single-page-however-tall approach is what a real multi-page PDF
    would need actual pagination (page-break rules, avoiding a card/table
    split mid-element, possibly a repeated header) to fix -- Adobe Reader's
    own page-size ceiling means a report tall enough (many stocks/trades)
    can trip its "page size out of range" warning even though Chrome's and
    macOS Preview's own PDF engines render it fine. render_html_to_image
    below is the other export option specifically because it has no page
    concept at all to run into that limit."""
    with sync_playwright() as playwright:
        # file:// pages block cross-file ES module imports (dossier-charts.js
        # importing chart-core.js, which imports its own quote/*.js modules)
        # under Chromium's default same-origin rules for the "null" file
        # origin -- this flag is the standard, documented way to allow that
        # for local files without standing up an HTTP server just for this.
        browser = playwright.chromium.launch(args=["--allow-file-access-from-files"])
        try:
            page = _render_ready_page(playwright, browser, html)
            return _print_current_page(page)
        finally:
            browser.close()


def render_html_to_image(html: str) -> bytes:
    """Render the same self-contained HTML document to one continuous PNG
    instead of a PDF -- no page-size concept at all (see render_html_to_pdf's
    own comment), so a report too tall for Adobe's PDF page-size ceiling
    still opens in literally any image viewer. Trades away the PDF's real
    selectable/searchable/copyable text for that.

    Rasterizes the SAME PDF render_html_to_pdf already produces, rather than
    driving a second, separate Chromium screenshot pass -- this used to be
    its own device_scale_factor + margin-injection + tiled-screenshot-and-
    stitch pipeline, because Chromium's own page.screenshot(full_page=True)
    silently drops content (blank bands, not an error) once the physical
    capture height gets large enough, which a busy trading month's report
    can and did trip. PyMuPDF rasterizing an already-finished PDF page has
    no such ceiling, needs no separate margin handling (the PDF's own margin
    is already baked into its page geometry), and is a single, much faster
    pass (~3s instead of ~20s on a real report) since the HTML/charts are
    only ever rendered once."""
    pdf_bytes = render_html_to_pdf(html)
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    page = doc[0]
    zoom = (PAGE_WIDTH_PX * IMAGE_OUTPUT_SCALE) / page.rect.width
    pixmap = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
    return pixmap.tobytes("png")


# How far below the measured content height the first, generous print pass
# reaches. Chromium's print layout can come out a little taller than the
# on-screen layout it was measured from (table/border pixel snapping —
# measured ~25px over a month report with nine US 复盘 cards), so the page
# is first printed with room to spare and then trimmed to where the content
# really ends (_trim_to_content).
_PRINT_SLACK_MIN_PX = 400
_PRINT_SLACK_RATIO = 0.1
_PX_TO_PT = 72 / 96

# Bottom of the lowest piece of text on screen, and the document's own
# height — the gap between them (footer padding, an icon taller than its
# text, ...) is kept below the last text line after trimming.
_TEXT_BOTTOM_JS = """() => {
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const range = document.createRange();
  let bottom = 0;
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (!node.textContent.trim()) continue;
    range.selectNodeContents(node);
    for (const rect of range.getClientRects()) {
      if (rect.width && rect.height) bottom = Math.max(bottom, rect.bottom + window.scrollY);
    }
  }
  return {bottom, height: document.documentElement.getBoundingClientRect().height};
}"""


def _print_current_page(page) -> bytes:
    """One continuous PDF page exactly as tall as the printed content.

    Sizing the page straight from the on-screen measurement used to leave
    the last few pixels (the footer) spilling onto an otherwise empty second
    page, because print layout is slightly taller than screen layout. So:
    print once with generous extra height (everything lands on page 1), then
    trim the page to the last printed text plus the same tail and margin."""
    metrics = page.evaluate(_TEXT_BOTTOM_JS)
    content_height = math.ceil(metrics["height"])
    tail_px = max(0.0, metrics["height"] - metrics["bottom"])
    slack = max(_PRINT_SLACK_MIN_PX, math.ceil(content_height * _PRINT_SLACK_RATIO))
    pdf_bytes = page.pdf(
        width=f"{PAGE_WIDTH_PX}px",
        height=f"{content_height + 2 * MARGIN_Y_PX + slack}px",
        print_background=True,
        margin={
            "top": f"{MARGIN_Y_PX}px", "bottom": f"{MARGIN_Y_PX}px",
            "left": f"{MARGIN_X_PX}px", "right": f"{MARGIN_X_PX}px",
        },
    )
    return _trim_to_content(pdf_bytes, tail_px=tail_px)


def _trim_to_content(pdf_bytes: bytes, *, tail_px: float) -> bytes:
    """Cut the single generous page down to its real content: last text
    line + tail_px + the bottom margin. Left untouched if Chromium still
    produced more than one page or the page has no text at all."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    if len(doc) != 1:
        return pdf_bytes
    page = doc[0]
    words = page.get_text("words")
    if not words:
        return pdf_bytes
    text_bottom_pt = max(word[3] for word in words)
    height_pt = min(page.rect.height, text_bottom_pt + (tail_px + MARGIN_Y_PX) * _PX_TO_PT)
    mediabox = page.mediabox
    # mediabox is in PDF coordinates (origin bottom-left): keep the top part.
    page.set_mediabox(fitz.Rect(mediabox.x0, mediabox.y1 - height_pt, mediabox.x1, mediabox.y1))
    return doc.tobytes(garbage=3, deflate=True)
