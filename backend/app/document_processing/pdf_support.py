"""Small PDF inspection/rendering boundary with no model or shell execution."""

import io
import threading

import pypdfium2
from pypdf import PdfReader

# PDFium requires serialized access even across independent documents/threads.
_RENDER_LOCK = threading.RLock()


def reader(source):
    return PdfReader(io.BytesIO(source) if isinstance(source, bytes) else source, strict=False)


def render_page(source, number=0, scale=1.2):
    with _RENDER_LOCK:
        with pypdfium2.PdfDocument(source if isinstance(source, bytes) else str(source)) as pdf:
            if not 0 <= number < len(pdf):
                raise IndexError("PDF page outside document")
            page = pdf[number]
            bitmap = page.render(scale=scale)
            try:
                image = bitmap.to_pil()
                output = io.BytesIO()
                image.save(output, format="PNG")
                return output.getvalue()
            finally:
                bitmap.close()
                page.close()
