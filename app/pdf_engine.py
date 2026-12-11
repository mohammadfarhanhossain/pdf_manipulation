import io
import os
import zipfile
from typing import List, Optional, Tuple

import fitz  # PyMuPDF
import openpyxl
import pdfplumber
from docx import Document
from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import A4, letter
from reportlab.pdfgen import canvas


def parse_page_ranges(range_str: str, total_pages: int) -> List[int]:
    """Parse 1-based page range string like '1-3, 5, 7-9' into 0-based page indices."""
    indices: List[int] = []
    if not range_str or not range_str.strip():
        return list(range(total_pages))
    for part in range_str.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start_s, end_s = part.split("-", 1)
            start = max(1, int(start_s.strip()))
            end = min(total_pages, int(end_s.strip()))
            for p in range(start, end + 1):
                indices.append(p - 1)
        else:
            p = int(part)
            if 1 <= p <= total_pages:
                indices.append(p - 1)
    return indices


def get_pdf_info(pdf_bytes: bytes, max_thumbs: int = 50) -> dict:
    """Return page count, metadata, and base64 PNG thumbnails for UI preview."""
    import base64

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    thumbs = []
    for i in range(min(len(doc), max_thumbs)):
        page = doc[i]
        pix = page.get_pixmap(matrix=fitz.Matrix(0.25, 0.25))
        b64 = base64.b64encode(pix.tobytes("png")).decode("ascii")
        thumbs.append({"page": i + 1, "thumbnail": f"data:image/png;base64,{b64}"})
    info = {
        "page_count": len(doc),
        "is_encrypted": doc.is_encrypted,
        "thumbnails": thumbs,
    }
    doc.close()
    return info


def merge_pdfs(files_bytes: List[bytes]) -> bytes:
    """Merge multiple PDFs into a single PDF."""
    out = fitz.open()
    for b in files_bytes:
        src = fitz.open(stream=b, filetype="pdf")
        out.insert_pdf(src)
        src.close()
    buf = io.BytesIO()
    out.save(buf, garbage=3, deflate=True)
    out.close()
    return buf.getvalue()


def split_pdf(
    pdf_bytes: bytes,
    mode: str = "all",
    ranges: str = "",
    every_n: int = 1,
) -> Tuple[bytes, str, str]:
    """
    Split PDF.
    mode='all': each page as a separate PDF in a ZIP.
    mode='ranges': extract specified ranges into a single PDF.
    mode='every_n': split into chunks of N pages in a ZIP.
    Returns (bytes, filename, media_type).
    """
    src = fitz.open(stream=pdf_bytes, filetype="pdf")
    total = len(src)

    if mode == "ranges":
        indices = parse_page_ranges(ranges, total)
        out = fitz.open()
        for idx in indices:
            out.insert_pdf(src, from_page=idx, to_page=idx)
        buf = io.BytesIO()
        out.save(buf, garbage=3, deflate=True)
        out.close()
        src.close()
        return buf.getvalue(), "split_pages.pdf", "application/pdf"

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if mode == "every_n":
            n = max(1, every_n)
            for i in range(0, total, n):
                end = min(i + n - 1, total - 1)
                out = fitz.open()
                out.insert_pdf(src, from_page=i, to_page=end)
                zf.writestr(f"pages_{i+1}_to_{end+1}.pdf", out.tobytes(garbage=3, deflate=True))
                out.close()
        else:
            for i in range(total):
                out = fitz.open()
                out.insert_pdf(src, from_page=i, to_page=i)
                zf.writestr(f"page_{i+1}.pdf", out.tobytes(garbage=3, deflate=True))
                out.close()

    src.close()
    return zip_buf.getvalue(), "split_pdfs.zip", "application/zip"


def organize_pdf(pdf_bytes: bytes, page_order: List[int]) -> bytes:
    """Reorder, duplicate, or delete pages using 1-based page_order."""
    src = fitz.open(stream=pdf_bytes, filetype="pdf")
    total = len(src)
    out = fitz.open()
    for p in page_order:
        if 1 <= p <= total:
            out.insert_pdf(src, from_page=p - 1, to_page=p - 1)
    buf = io.BytesIO()
    out.save(buf, garbage=3, deflate=True)
    out.close()
    src.close()
    return buf.getvalue()


def compress_pdf(pdf_bytes: bytes, level: str = "medium") -> bytes:
    """Compress PDF with 'low', 'medium', or 'extreme' compression."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")

    if level in ("medium", "extreme"):
        dpi_target = 150 if level == "medium" else 96
        quality = 75 if level == "medium" else 50
        for page in doc:
            for img_info in page.get_images(full=True):
                xref = img_info[0]
                try:
                    base_img = doc.extract_image(xref)
                    img_bytes = base_img["image"]
                    pil_img = Image.open(io.BytesIO(img_bytes))
                    if pil_img.mode in ("RGBA", "P"):
                        pil_img = pil_img.convert("RGB")
                    max_dim = 1600 if level == "medium" else 1000
                    if max(pil_img.size) > max_dim:
                        pil_img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                    out_img = io.BytesIO()
                    pil_img.save(out_img, format="JPEG", quality=quality, optimize=True)
                    doc.update_stream(xref, out_img.getvalue())
                except Exception:
                    pass

    buf = io.BytesIO()
    doc.save(buf, garbage=4, deflate=True, clean=True)
    doc.close()
    return buf.getvalue()


def rotate_pdf(pdf_bytes: bytes, angle: int = 90, pages: str = "") -> bytes:
    """Rotate all or specified pages by 90, 180, or 270 degrees."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    indices = parse_page_ranges(pages, len(doc))
    for idx in indices:
        page = doc[idx]
        page.set_rotation((page.rotation + angle) % 360)
    buf = io.BytesIO()
    doc.save(buf, garbage=3, deflate=True)
    doc.close()
    return buf.getvalue()


def pdf_to_images(
    pdf_bytes: bytes, fmt: str = "jpg", dpi: int = 150
) -> Tuple[bytes, str, str]:
    """Convert PDF pages to JPG or PNG. Returns single image or ZIP."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    zoom = dpi / 72.0
    mat = fitz.Matrix(zoom, zoom)
    ext = "jpg" if fmt.lower() in ("jpg", "jpeg") else "png"
    media = "image/jpeg" if ext == "jpg" else "image/png"

    if len(doc) == 1:
        pix = doc[0].get_pixmap(matrix=mat)
        img_bytes = pix.tobytes("jpeg" if ext == "jpg" else "png")
        doc.close()
        return img_bytes, f"page_1.{ext}", media

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, page in enumerate(doc):
            pix = page.get_pixmap(matrix=mat)
            img_bytes = pix.tobytes("jpeg" if ext == "jpg" else "png")
            zf.writestr(f"page_{i+1}.{ext}", img_bytes)
    doc.close()
    return zip_buf.getvalue(), f"pdf_images_{ext}.zip", "application/zip"


def images_to_pdf(
    images_bytes: List[bytes], page_size: str = "fit", orientation: str = "portrait"
) -> bytes:
    """Convert multiple images into a single PDF."""
    out = fitz.open()
    for b in images_bytes:
        img = Image.open(io.BytesIO(b))
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        img_buf = io.BytesIO()
        img.save(img_buf, format="JPEG", quality=92)
        img_bytes = img_buf.getvalue()

        w, h = img.size
        if page_size == "fit":
            pw, ph = w, h
        else:
            pw, ph = (595, 842) if page_size.upper() == "A4" else (612, 792)
            if orientation == "landscape":
                pw, ph = ph, pw

        page = out.new_page(width=pw, height=ph)
        rect = fitz.Rect(0, 0, pw, ph)
        page.insert_image(rect, stream=img_bytes, keep_proportion=True)

    buf = io.BytesIO()
    out.save(buf, garbage=3, deflate=True)
    out.close()
    return buf.getvalue()


def pdf_to_word(pdf_bytes: bytes, temp_dir: str) -> bytes:
    """Convert PDF to DOCX using pdf2docx."""
    from pdf2docx import Converter

    in_path = os.path.join(temp_dir, "input.pdf")
    out_path = os.path.join(temp_dir, "output.docx")
    with open(in_path, "wb") as f:
        f.write(pdf_bytes)
    cv = Converter(in_path)
    cv.convert(out_path)
    cv.close()
    with open(out_path, "rb") as f:
        return f.read()


def pdf_to_excel(pdf_bytes: bytes) -> bytes:
    """Extract tables (or text lines) from PDF into an XLSX workbook."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Extracted Data"
    row_idx = 1

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page_num, page in enumerate(pdf.pages, start=1):
            tables = page.extract_tables()
            if tables:
                for table in tables:
                    for row in table:
                        cleaned = [cell if cell is not None else "" for cell in row]
                        ws.append(cleaned)
                        row_idx += 1
                    ws.append([])
            else:
                text = page.extract_text() or ""
                for line in text.splitlines():
                    ws.append([line])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def pdf_to_text(pdf_bytes: bytes, as_html: bool = False) -> Tuple[bytes, str, str]:
    """Extract text or HTML from PDF."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    parts = []
    for i, page in enumerate(doc):
        if as_html:
            parts.append(f"<div class='page' data-page='{i+1}'>\n{page.get_text('html')}\n</div>")
        else:
            parts.append(f"--- Page {i+1} ---\n{page.get_text('text')}")
    doc.close()
    content = "\n\n".join(parts).encode("utf-8")
    if as_html:
        return content, "extracted.html", "text/html"
    return content, "extracted.txt", "text/plain"


def text_or_docx_to_pdf(file_bytes: bytes, filename: str) -> bytes:
    """Convert .txt or .docx to PDF."""
    lines: List[str] = []
    if filename.lower().endswith(".docx"):
        doc = Document(io.BytesIO(file_bytes))
        for p in doc.paragraphs:
            lines.append(p.text)
    else:
        lines = file_bytes.decode("utf-8", errors="replace").splitlines()

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    width, height = A4
    y = height - 50
    c.setFont("Helvetica", 11)
    for line in lines:
        if y < 50:
            c.showPage()
            c.setFont("Helvetica", 11)
            y = height - 50
        c.drawString(50, y, line[:110])
        y -= 16
    c.save()
    return buf.getvalue()


def watermark_pdf(
    pdf_bytes: bytes,
    text: str = "CONFIDENTIAL",
    opacity: float = 0.25,
    font_size: int = 48,
    angle: int = 45,
) -> bytes:
    """Add a text watermark to every page of a PDF."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    for page in doc:
        rect = page.rect
        cx, cy = rect.width / 2, rect.height / 2
        # Use insert_text with rotate or morph
        tw = fitz.get_text_length(text, fontname="helv", fontsize=font_size)
        p = fitz.Point(cx - tw / 2, cy)
        page.insert_text(
            p,
            text,
            fontname="helv",
            fontsize=font_size,
            color=(0.5, 0.5, 0.5),
            fill_opacity=max(0.05, min(1.0, opacity)),
            rotate=angle if angle in (0, 90, 180, 270) else 0,
        )
    buf = io.BytesIO()
    doc.save(buf, garbage=3, deflate=True)
    doc.close()
    return buf.getvalue()


def add_page_numbers(
    pdf_bytes: bytes,
    position: str = "bottom-center",
    start_num: int = 1,
    fmt: str = "{n} / {total}",
) -> bytes:
    """Add page numbers to every page."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    total = len(doc)
    for i, page in enumerate(doc):
        rect = page.rect
        label = fmt.replace("{n}", str(start_num + i)).replace("{total}", str(total + start_num - 1))
        margin = 24
        if "top" in position:
            y = margin
        else:
            y = rect.height - margin

        if "left" in position:
            x = margin
        elif "right" in position:
            x = rect.width - margin - fitz.get_text_length(label, fontname="helv", fontsize=10)
        else:
            x = (rect.width - fitz.get_text_length(label, fontname="helv", fontsize=10)) / 2

        page.insert_text(
            fitz.Point(x, y),
            label,
            fontname="helv",
            fontsize=10,
            color=(0.2, 0.2, 0.2),
        )
    buf = io.BytesIO()
    doc.save(buf, garbage=3, deflate=True)
    doc.close()
    return buf.getvalue()


def protect_pdf(pdf_bytes: bytes, password: str) -> bytes:
    """Encrypt PDF with AES-256 password."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.encrypt(password, algorithm="AES-256")
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def unlock_pdf(pdf_bytes: bytes, password: str) -> bytes:
    """Remove password from an encrypted PDF."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    if reader.is_encrypted:
        res = reader.decrypt(password)
        if res == 0:
            raise ValueError("Incorrect password for this PDF.")
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def repair_pdf(pdf_bytes: bytes) -> bytes:
    """Attempt to repair/rebuild a damaged PDF."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    buf = io.BytesIO()
    doc.save(buf, garbage=4, deflate=True, clean=True)
    doc.close()
    return buf.getvalue()


def extract_images(pdf_bytes: bytes) -> bytes:
    """Extract all embedded images from a PDF into a ZIP archive."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    zip_buf = io.BytesIO()
    seen = set()
    count = 0
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for page_idx, page in enumerate(doc):
            for img_info in page.get_images(full=True):
                xref = img_info[0]
                if xref in seen:
                    continue
                seen.add(xref)
                base_img = doc.extract_image(xref)
                ext = base_img.get("ext", "png")
                count += 1
                zf.writestr(f"image_{count}_p{page_idx+1}.{ext}", base_img["image"])
    doc.close()
    if count == 0:
        raise ValueError("No embedded images found in this PDF.")
    return zip_buf.getvalue()


def crop_pdf(
    pdf_bytes: bytes, top: float = 0, right: float = 0, bottom: float = 0, left: float = 0
) -> bytes:
    """Crop margins (in points) from all pages."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    for page in doc:
        r = page.rect
        new_rect = fitz.Rect(
            r.x0 + left,
            r.y0 + top,
            max(r.x0 + left + 10, r.x1 - right),
            max(r.y0 + top + 10, r.y1 - bottom),
        )
        page.set_cropbox(new_rect)
    buf = io.BytesIO()
    doc.save(buf, garbage=3, deflate=True)
    doc.close()
    return buf.getvalue()


def ocr_pdf(pdf_bytes: bytes, lang: str = "eng") -> Tuple[bytes, str, str]:
    """Extract text from scanned PDF using pytesseract if available, else PyMuPDF text."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    parts = []
    try:
        import pytesseract
        has_tess = True
    except ImportError:
        has_tess = False

    for i, page in enumerate(doc):
        text = page.get_text("text").strip()
        if not text and has_tess:
            pix = page.get_pixmap(dpi=200)
            img = Image.open(io.BytesIO(pix.tobytes("png")))
            text = pytesseract.image_to_string(img, lang=lang).strip()
        parts.append(f"--- Page {i+1} ---\n{text}")
    doc.close()
    return "\n\n".join(parts).encode("utf-8"), "ocr_extracted.txt", "text/plain"


def sign_pdf(
    pdf_bytes: bytes,
    sig_data_url: str,
    page_num: int = 1,
    pages: str = "",
    x_pct: float = 70.0,
    y_pct: float = 80.0,
    width_pct: float = 20.0,
) -> bytes:
    """Stamp a drawn/uploaded PNG signature onto a PDF page."""
    import base64

    if "," in sig_data_url:
        sig_data_url = sig_data_url.split(",", 1)[1]
    sig_bytes = base64.b64decode(sig_data_url)

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    indices = parse_page_ranges(pages, len(doc)) if pages.strip() else [max(0, min(len(doc) - 1, page_num - 1))]
    for idx in indices:
        page = doc[idx]
        r = page.rect
        w = r.width * (width_pct / 100.0)
        h = w * 0.45
        x0 = r.width * (x_pct / 100.0) - w / 2
        y0 = r.height * (y_pct / 100.0) - h / 2
        rect = fitz.Rect(x0, y0, x0 + w, y0 + h)
        page.insert_image(rect, stream=sig_bytes, keep_proportion=True)

    buf = io.BytesIO()
    doc.save(buf, garbage=3, deflate=True)
    doc.close()
    return buf.getvalue()


def compare_pdfs(pdf1_bytes: bytes, pdf2_bytes: bytes) -> bytes:
    """Compare two PDFs line-by-line and return an HTML diff report."""
    import difflib

    d1 = fitz.open(stream=pdf1_bytes, filetype="pdf")
    d2 = fitz.open(stream=pdf2_bytes, filetype="pdf")
    t1 = [f"[Page {i+1}] {line}" for i, p in enumerate(d1) for line in p.get_text("text").splitlines()]
    t2 = [f"[Page {i+1}] {line}" for i, p in enumerate(d2) for line in p.get_text("text").splitlines()]
    d1.close()
    d2.close()

    html_diff = difflib.HtmlDiff(wrapcolumn=90).make_file(
        t1, t2, fromdesc="PDF 1 (Original)", todesc="PDF 2 (Modified)"
    )
    return html_diff.encode("utf-8")


def redact_pdf(pdf_bytes: bytes, terms: str) -> bytes:
    """Permanently redact (black out) comma-separated text terms across all pages."""
    keywords = [t.strip() for t in terms.split(",") if t.strip()]
    if not keywords:
        raise ValueError("Please provide at least one text/term to redact.")
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    for page in doc:
        for kw in keywords:
            for rect in page.search_for(kw):
                page.add_redact_annot(rect, fill=(0, 0, 0))
        page.apply_redactions()
    buf = io.BytesIO()
    doc.save(buf, garbage=4, deflate=True)
    doc.close()
    return buf.getvalue()


def add_text_overlay(
    pdf_bytes: bytes,
    text: str = "OVERLAY",
    x: float = 100,
    y: float = 100,
    font_size: int = 12,
    font_color: Tuple[float, float, float] = (0, 0, 0),
    pages: str = "",
) -> bytes:
    """Add a text overlay to specified (or all) pages of a PDF.

    pages: comma-separated 1-based page numbers/ranges (e.g. '1-3, 5'). Empty = all pages.
    """
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    indices = parse_page_ranges(pages, len(doc)) if pages.strip() else list(range(len(doc)))
    for idx in indices:
        page = doc[idx]
        page.insert_text(
            fitz.Point(x, y),
            text,
            fontname="helv",
            fontsize=font_size,
            color=font_color,
        )
    buf = io.BytesIO()
    doc.save(buf, garbage=3, deflate=True)
    doc.close()
    return buf.getvalue()


def batch_process(
    files: List[Tuple[str, bytes]],
    action: str = "compress",
    param: str = "",
) -> bytes:
    """Apply compress, watermark, protect, or repair to multiple PDFs and return a ZIP."""
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for fname, data in files:
            if action == "compress":
                out = compress_pdf(data, level=param or "medium")
            elif action == "watermark":
                out = watermark_pdf(data, text=param or "CONFIDENTIAL")
            elif action == "protect":
                if not param:
                    raise ValueError("Password is required for batch protect.")
                out = protect_pdf(data, password=param)
            else:
                out = repair_pdf(data)
            zf.writestr(f"processed_{fname}", out)
    return zip_buf.getvalue()
