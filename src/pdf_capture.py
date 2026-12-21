"""
pdf_capture.py — inbound PDF documents → images for Claude vision.

One-file boundary for PDF rendering (pypdfium2, pure pip — no system poppler).
Elternbriefe/Kita-Infos often arrive as PDFs; we render the first pages to JPEG
and feed them through the SAME vision path as photos. Raw bytes stay transient
(GDPR extract-then-delete): nothing is written to disk, failures log the
exception TYPE only, never content.
"""

import base64
import io
import logging

log = logging.getLogger("mara.pdf")

MAX_PAGES = 3          # an Elternbrief is 1-2 pages; cap the token cost
RENDER_SCALE = 2.0     # ~144 dpi — plenty for Claude to read letter text


def pdf_to_vision_blocks(data: bytes) -> list:
    """Render up to MAX_PAGES pages into Claude vision image blocks.
    Returns [] if the PDF can't be opened (encrypted, corrupt, not a PDF)."""
    try:
        import pypdfium2 as pdfium
        from PIL import Image  # noqa: F401  (pypdfium2 renders via PIL)

        doc = pdfium.PdfDocument(data)
        blocks = []
        try:
            for i, page in enumerate(doc):
                if i >= MAX_PAGES:
                    break
                # Cap rendered pixels: phone-scan PDFs carry huge page boxes, and a
                # fixed 2x scale on those exceeds Claude's ~8000px image limit — the
                # whole turn then crashes (Jonas's Stundenplan, 2026-09-03). Target
                # <=2000px on the long side; normal A4 keeps the full 2x sharpness.
                w, h = page.get_size()
                scale = min(RENDER_SCALE, 2000.0 / max(w, h, 1))
                bitmap = page.render(scale=scale)
                img = bitmap.to_pil().convert("RGB")
                buf = io.BytesIO()
                img.save(buf, "JPEG", quality=80)
                blocks.append({"type": "image", "source": {
                    "type": "base64", "media_type": "image/jpeg",
                    "data": base64.b64encode(buf.getvalue()).decode(),
                }})
                page.close()
        finally:
            doc.close()
        return blocks
    except Exception as e:
        log.info("pdf render failed: %s", type(e).__name__)  # type only, never content
        try:  # DB-visible trace (same pattern as voicedbg/wadbg) — never break the pipeline
            from .db import log_event
            log_event(None, f"pdfdbg:render:{type(e).__name__}"[:120])
        except Exception:
            pass
        return []
