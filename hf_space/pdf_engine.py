import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
import zipfile
from collections import Counter, OrderedDict
from typing import List, Optional, Tuple

log = logging.getLogger(__name__)

try:
    # Optional HEIC/HEIF (iPhone photos) support via pillow-heif.
    from pillow_heif import register_heif_opener

    register_heif_opener()
except Exception:  # pragma: no cover - dependency is optional at runtime
    pass


def _to_rgb(img):
    """Normalize any PIL image mode to RGB (JPEG-encodable), flattening
    transparency onto a white background."""
    if img.mode == "RGB":
        return img
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    return img.convert("RGB")

import pymupdf as fitz  # PyMuPDF (fitz import name is deprecated)
import openpyxl
import pdfplumber
from docx import Document
from PIL import Image, ImageOps
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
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


def _open_source(source):
    """Open a PDF from bytes or a filesystem path (path = mmap, low RAM)."""
    if isinstance(source, (str, os.PathLike)):
        return fitz.open(str(source))
    return fitz.open(stream=source, filetype="pdf")


def _save_doc(doc, out_path=None, **save_kwargs):
    """Save doc to out_path (returns path) or to bytes (returns bytes)."""
    if out_path:
        doc.save(out_path, **save_kwargs)
        return str(out_path)
    buf = io.BytesIO()
    doc.save(buf, **save_kwargs)
    return buf.getvalue()


def get_pdf_info(source, max_thumbs: int = 200) -> dict:
    """Return page count, metadata, and base64 PNG thumbnails for UI preview.

    max_thumbs <= 0 means thumbnails for every page.
    """
    import base64

    doc = _open_source(source)
    if doc.needs_pass:
        doc.close()
        raise ValueError("This PDF is password-protected. Use the Unlock tool first.")
    thumbs = []
    thumb_count = len(doc) if max_thumbs <= 0 else min(len(doc), max_thumbs)
    for i in range(thumb_count):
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


def merge_pdfs_path(paths: List[str], out_path: str) -> str:
    """Merge PDFs from disk paths into out_path (low RAM for huge files)."""
    out = fitz.open()
    for p in paths:
        src = fitz.open(p)
        out.insert_pdf(src)
        src.close()
    out.save(out_path, garbage=3, deflate=True)
    out.close()
    return out_path


def split_pdf(
    source,
    mode: str = "all",
    ranges: str = "",
    every_n: int = 1,
    out_path=None,
) -> Tuple[bytes, str, str]:
    """Split PDF.

    mode='all': each page as a separate PDF in a ZIP.
    mode='ranges': extract specified ranges into a single PDF.
    mode='every_n': split into chunks of N pages in a ZIP.
    Returns (bytes, filename, media_type).
    """
    src = _open_source(source)
    total = len(src)

    if mode == "ranges":
        indices = parse_page_ranges(ranges, total)
        out = fitz.open()
        for idx in indices:
            out.insert_pdf(src, from_page=idx, to_page=idx)
        saved = _save_doc(out, out_path, garbage=3, deflate=True)
        out.close()
        src.close()
        return saved, "split_pages.pdf", "application/pdf"

    zip_target = out_path or io.BytesIO()
    with zipfile.ZipFile(zip_target, "w", zipfile.ZIP_DEFLATED) as zf:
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
    return (str(out_path) if out_path else zip_target.getvalue()), "split_pdfs.zip", "application/zip"


def organize_pdf(source, page_order: List[int], out_path=None):
    """Reorder, duplicate, or delete pages using 1-based page_order."""
    src = _open_source(source)
    total = len(src)
    out = fitz.open()
    for p in page_order:
        if 1 <= p <= total:
            out.insert_pdf(src, from_page=p - 1, to_page=p - 1)
    if len(out) == 0:
        out.close()
        src.close()
        raise ValueError("None of the requested pages exist in this PDF.")
    saved = _save_doc(out, out_path, garbage=3, deflate=True)
    out.close()
    src.close()
    return saved


def _recompress_images(doc, level: str) -> None:
    if level not in ("medium", "extreme"):
        return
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
            except Exception as exc:
                log.warning("compress_pdf skipped image xref=%s: %s", xref, exc)
                continue


def compress_pdf(source, level: str = "medium", out_path=None):
    """Compress PDF with 'low', 'medium', or 'extreme' compression."""
    doc = _open_source(source)
    _recompress_images(doc, level)
    saved = _save_doc(doc, out_path, garbage=4, deflate=True, clean=True)
    doc.close()
    return saved


def compress_pdf_path(in_path: str, out_path: str, level: str = "medium") -> str:
    """Compress a PDF on disk into out_path (low RAM for huge files)."""
    return compress_pdf(in_path, level=level, out_path=out_path)


def rotate_pdf(source, angle: int = 90, pages: str = "", out_path=None):
    """Rotate all or specified pages by 90, 180, or 270 degrees."""
    doc = _open_source(source)
    indices = parse_page_ranges(pages, len(doc))
    for idx in indices:
        page = doc[idx]
        page.set_rotation((page.rotation + angle) % 360)
    saved = _save_doc(doc, out_path, garbage=3, deflate=True)
    doc.close()
    return saved


def pdf_to_images_path(in_path: str, out_base: str, fmt: str = "jpg", dpi: int = 150) -> Tuple[str, str, str]:
    """Disk-based pdf_to_images: writes single image or ZIP to out_base+ext.

    Returns (final_path, filename, media_type). Only one rendered page is
    held in memory at a time and the ZIP is written straight to disk.
    """
    doc = fitz.open(in_path)
    zoom = dpi / 72.0
    mat = fitz.Matrix(zoom, zoom)
    ext = "jpg" if fmt.lower() in ("jpg", "jpeg") else "png"
    media = "image/jpeg" if ext == "jpg" else "image/png"
    encoder = "jpeg" if ext == "jpg" else "png"

    if len(doc) == 1:
        pix = doc[0].get_pixmap(matrix=mat)
        final_path = out_base + "." + ext
        pix.save(final_path)
        doc.close()
        return final_path, f"page_1.{ext}", media

    final_path = out_base + ".zip"
    with zipfile.ZipFile(final_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, page in enumerate(doc):
            pix = page.get_pixmap(matrix=mat)
            zf.writestr(f"page_{i + 1}.{ext}", pix.tobytes(encoder))
    doc.close()
    return final_path, f"pdf_images_{ext}.zip", "application/zip"


def images_to_pdf(
    images, page_size: str = "fit", orientation: str = "portrait", out_path=None
):
    """Convert multiple images (bytes or disk paths) into a single PDF."""
    out = fitz.open()
    for idx, b in enumerate(images, start=1):
        try:
            if isinstance(b, (str, os.PathLike)):
                img = Image.open(str(b))
            else:
                img = Image.open(io.BytesIO(b))
            img.load()
            img = ImageOps.exif_transpose(img)  # honor phone-camera orientation
            img = _to_rgb(img)
            img_buf = io.BytesIO()
            img.save(img_buf, format="JPEG", quality=92)
        except Exception as exc:
            out.close()
            raise ValueError(
                f"Image {idx} could not be read as an image "
                f"(supported: JPG, PNG, WebP, BMP, GIF, HEIC). Error: {exc}"
            ) from exc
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

    saved = _save_doc(out, out_path, garbage=3, deflate=True)
    out.close()
    return saved


def resize_image(
    source,
    width: int = 0,
    height: int = 0,
    fmt: str = "jpg",
    quality: int = 85,
    out_path=None,
) -> Tuple[bytes, str, str]:
    """Resize an image (preserve aspect ratio if only one dimension given).

    fmt: 'jpg' | 'png' | 'webp'. Source may be bytes or a disk path.
    Returns (bytes-or-out_path, filename, media_type); with out_path the
    resized image is written straight there.
    """
    try:
        img = Image.open(str(source)) if isinstance(source, (str, os.PathLike)) else Image.open(io.BytesIO(source))
        img.load()
    except Exception as exc:
        raise ValueError(f"Could not read the image file. Error: {exc}") from exc
    img = ImageOps.exif_transpose(img)
    if width <= 0 and height <= 0:
        raise ValueError("Please specify a width, a height, or both.")
    w, h = img.size
    if width > 0 and height > 0:
        new_size = (int(width), int(height))
    elif width > 0:
        new_size = (int(width), max(1, round(h * width / w)))
    else:
        new_size = (max(1, round(w * height / h)), int(height))
    if new_size != img.size:
        img = img.resize(new_size, Image.Resampling.LANCZOS)

    fmt = fmt.lower()
    if fmt in ("jpg", "jpeg"):
        fname, mtype = "resized.jpg", "image/jpeg"

        def _save(dest):
            _to_rgb(img).save(dest, format="JPEG", quality=max(1, min(100, quality)), optimize=True)

    elif fmt == "webp":
        fname, mtype = "resized.webp", "image/webp"

        def _save(dest):
            img.save(dest, format="WEBP", quality=max(1, min(100, quality)))

    else:
        fname, mtype = "resized.png", "image/png"

        def _save(dest):
            img.save(dest, format="PNG", optimize=True)

    if out_path:
        _save(str(out_path))
        return str(out_path), fname, mtype
    buf = io.BytesIO()
    _save(buf)
    return buf.getvalue(), fname, mtype


def make_passport_photo(
    source, copies: int = 8, out_type: str = "sheet-pdf", out_path=None
) -> Tuple[bytes, str, str]:
    """Crop a portrait passport photo (35×45 mm @300dpi) with face-aware crop.

    out_type='sheet-pdf': print-ready 4×6 inch PDF sheet with `copies` photos.
    out_type='single-jpg': one 413×532 JPG.
    Background is left as-is (use Remove Background first if needed).
    """
    try:
        img = Image.open(str(source)) if isinstance(source, (str, os.PathLike)) else Image.open(io.BytesIO(source))
        img.load()
    except Exception as exc:
        raise ValueError(f"Could not read the image file. Error: {exc}") from exc
    img = ImageOps.exif_transpose(img)
    img = _to_rgb(img)
    target_w, target_h = 413, 532  # 35×45mm @300dpi
    aspect = target_w / target_h

    # Face-aware crop when OpenCV Haar finds a face; otherwise centre crop.
    crop = None
    try:
        import cv2
        import numpy as np

        arr = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2GRAY)
        cascade = cv2.CascadeClassifier(
            os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
        )
        faces = cascade.detectMultiScale(arr, scaleFactor=1.1, minNeighbors=5, minSize=(30, 30))
        if len(faces):
            fx, fy, fw, fh = max(faces, key=lambda f: f[2] * f[3])
            crop_h = int(fh * 2.4)
            crop_w = int(crop_h * aspect)
            cx = fx + fw // 2
            x0 = min(max(0, cx - crop_w // 2), max(0, img.width - crop_w))
            y0 = min(max(0, fy - int(fh * 0.55)), max(0, img.height - crop_h))
            crop = img.crop((x0, y0, x0 + crop_w, y0 + crop_h))
    except Exception as exc:
        log.warning("passport face detection skipped: %s", exc)
    if crop is None:
        w, h = img.size
        if w / h > aspect:
            new_w = int(h * aspect)
            x0 = (w - new_w) // 2
            crop = img.crop((x0, 0, x0 + new_w, h))
        else:
            new_h = int(w / aspect)
            y0 = max(0, (h - new_h) // 3)  # bias toward head/top
            crop = img.crop((0, y0, w, y0 + new_h))
    photo = crop.resize((target_w, target_h), Image.Resampling.LANCZOS)

    if out_type == "single-jpg":
        if out_path:
            photo.save(str(out_path), format="JPEG", quality=92)
            return str(out_path), "passport_photo.jpg", "image/jpeg"
        buf = io.BytesIO()
        photo.save(buf, format="JPEG", quality=92)
        return buf.getvalue(), "passport_photo.jpg", "image/jpeg"

    # 4x6 inch sheet (288x432 pt), white background, copies in a grid.
    copies = max(1, min(20, int(copies)))
    cols = 2
    rows = (copies + cols - 1) // cols
    page_w, page_h = 288, 432
    margin, gap = 18, 10
    cell_w = (page_w - 2 * margin - (cols - 1) * gap) / cols
    cell_h = (page_h - 2 * margin - (rows - 1) * gap) / rows
    # Keep true 35:45 aspect inside each cell.
    if cell_w / cell_h > aspect:
        cell_w = cell_h * aspect
    else:
        cell_h = cell_w / aspect
    out = fitz.open()
    page = out.new_page(width=page_w, height=page_h)
    photo_buf = io.BytesIO()
    photo.save(photo_buf, format="JPEG", quality=92)
    photo_bytes = photo_buf.getvalue()
    placed = 0
    for r in range(rows):
        for cidx in range(cols):
            if placed >= copies:
                break
            x0 = margin + cidx * (cell_w + gap)
            y0 = margin + r * (cell_h + gap)
            page.insert_image(fitz.Rect(x0, y0, x0 + cell_w, y0 + cell_h),
                              stream=photo_bytes, keep_proportion=True)
            placed += 1
    saved = _save_doc(out, out_path, garbage=3, deflate=True)
    out.close()
    return saved, "passport_photos_4x6.pdf", "application/pdf"


def fill_pdf_form(source, values, out_path=None):
    """Fill AcroForm fields from a {field_name: value} dict and return PDF bytes.

    Checkbox/radio boolean True fills; text/combobox values are strings.
    Unknown field names are ignored (listed in the ValueError if none match).
    """
    if not isinstance(values, dict) or not values:
        raise ValueError('Please provide form values as JSON, e.g. {"name": "Rahim"}.')
    return _fill_pdf_form_impl(source, values, out_path=out_path)


def _fill_pdf_form_impl(source, values, out_path=None):
    doc = _open_source(source)
    filled = 0
    found = set()
    for page in doc:
        for widget in page.widgets():
            if widget.field_name in values:
                try:
                    widget.field_value = values[widget.field_name]
                    widget.update()
                    filled += 1
                    found.add(widget.field_name)
                except Exception as exc:
                    log.warning("form fill skipped field %s: %s", widget.field_name, exc)
    if not found:
        doc.close()
        raise ValueError(
            "None of the provided field names exist in this PDF form. "
            "Use the Get Form Fields tool to list them."
        )
    saved = _save_doc(doc, out_path, garbage=3, deflate=True)
    doc.close()
    return saved


def get_pdf_form_fields(source) -> dict:
    """List AcroForm fields: [{name, type, value, options}]."""
    doc = _open_source(source)
    if doc.needs_pass:
        doc.close()
        raise ValueError("This PDF is password-protected. Use the Unlock tool first.")
    fields = []
    seen = set()
    for page in doc:
        for widget in page.widgets():
            name = widget.field_name
            if not name or name in seen:
                continue
            seen.add(name)
            options = []
            try:
                if widget.choice_values:
                    options = list(widget.choice_values)
            except Exception:
                pass
            fields.append({
                "name": name,
                "type": widget.field_type_string,
                "value": widget.field_value if isinstance(widget.field_value, (str, bool)) else "",
                "options": options,
            })
    doc.close()
    return {"fields": fields}


def remove_background(source, out_path=None) -> Tuple[bytes, str, str]:
    """Remove image background with rembg (u2net). Returns PNG with alpha.

    The model (~170 MB) downloads on first use to the rembg cache dir.
    Raises ValueError with a clear message if rembg is unavailable.
    """
    try:
        from rembg import new_session, remove
    except Exception as exc:
        raise ValueError(
            "Background removal is unavailable on the server (rembg package not installed)."
        ) from exc
    try:
        img = Image.open(str(source)) if isinstance(source, (str, os.PathLike)) else Image.open(io.BytesIO(source))
        img.load()
    except Exception as exc:
        raise ValueError(f"Could not read the image file. Error: {exc}") from exc
    # Model cache: default ~/.u2net may not be writable (service accounts,
    # sandboxes) — fall back to a tempdir-based U2NET_HOME.
    if not os.environ.get("U2NET_HOME"):
        import tempfile

        model_home = os.path.join(tempfile.gettempdir(), "pdfm-u2net")
        try:
            os.makedirs(model_home, exist_ok=True)
            os.environ["U2NET_HOME"] = model_home
        except Exception:
            pass
    try:
        session = new_session("u2net")
        out = remove(img, session=session)
    except Exception as exc:
        raise ValueError(
            f"Background removal failed (model may still be downloading). Error: {exc}"
        ) from exc
    if out_path:
        out.save(str(out_path), format="PNG")
        return str(out_path), "no_background.png", "image/png"
    buf = io.BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue(), "no_background.png", "image/png"


def sign_pdf_cert(
    source,
    p12_bytes: bytes,
    password: str,
    reason: str = "",
    location: str = "",
    signer_name: str = "",
    out_path=None,
):
    """Cryptographically sign a PDF with a PKCS#12 certificate (pyHanko)."""
    try:
        from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
        from pyhanko.sign import sign_pdf
        from pyhanko.sign.fields import SigFieldSpec
        from pyhanko.sign.signers import PdfSignatureMetadata, SimpleSigner
    except Exception as exc:
        raise ValueError(
            "Digital signing is unavailable on the server (pyhanko not installed)."
        ) from exc
    # Pre-validate the PKCS#12 ourselves for a clean wrong-password error
    # (pyhanko's loader can otherwise defer the failure to signing time).
    try:
        from cryptography.hazmat.primitives.serialization import pkcs12 as _pkcs12

        _pkcs12.load_key_and_certificates(p12_bytes, password.encode("utf-8"))
    except Exception as exc:
        raise ValueError(
            f"Could not load the certificate (wrong password or corrupted .p12 file): {exc}"
        ) from exc

    # pyhanko's load_pkcs12 expects a filesystem path.
    import tempfile

    p12_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".p12", delete=False) as tf:
            tf.write(p12_bytes)
            p12_path = tf.name
        signer = SimpleSigner.load_pkcs12(p12_path, passphrase=password.encode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Could not load the certificate (wrong password or corrupted .p12 file): {exc}") from exc
    finally:
        if p12_path:
            try:
                os.unlink(p12_path)
            except OSError:
                pass

    doc = _open_source(source)
    if doc.needs_pass:
        doc.close()
        raise ValueError("This PDF is password-protected. Use the Unlock tool first.")
    page_rect = doc[0].rect if len(doc) else fitz.Rect(0, 0, 612, 792)
    doc.close()
    # Signature appearance box in PDF coordinates (origin bottom-left).
    box = (max(0, page_rect.width - 240), 30, max(60, page_rect.width - 20), 110)
    meta = PdfSignatureMetadata(
        field_name="Signature1",
        reason=reason or None,
        location=location or None,
        name=signer_name or None,
    )
    in_fh = open(str(source), "rb") if isinstance(source, (str, os.PathLike)) else io.BytesIO(source)
    try:
        writer = IncrementalPdfFileWriter(in_fh)
        if out_path:
            with open(str(out_path), "wb") as out:
                sign_pdf(
                    writer, meta, signer,
                    new_field_spec=SigFieldSpec(sig_field_name="Signature1", on_page=0, box=box),
                    output=out,
                )
            return str(out_path)
        out = io.BytesIO()
        sign_pdf(
            writer, meta, signer,
            new_field_spec=SigFieldSpec(sig_field_name="Signature1", on_page=0, box=box),
            output=out,
        )
        return out.getvalue()
    except Exception as exc:
        log.exception("digital signing failed")
        raise ValueError(f"Digital signing failed: {exc}") from exc
    finally:
        in_fh.close()


def pdf_to_word(source, out_path=None):
    """Convert PDF to DOCX using pdf2docx.

    Accepts bytes or a disk path. With out_path the DOCX is written straight
    there and the path returned; otherwise DOCX bytes are returned.
    Manages its own temporary directory so callers never leak temp files.
    """
    import tempfile

    from pdf2docx import Converter

    is_path = isinstance(source, (str, os.PathLike))
    with tempfile.TemporaryDirectory() as temp_dir:
        if is_path:
            in_path = str(source)
        else:
            in_path = os.path.join(temp_dir, "input.pdf")
            with open(in_path, "wb") as f:
                f.write(source)
        dest = str(out_path) if out_path else os.path.join(temp_dir, "output.docx")
        cv = Converter(in_path)
        try:
            cv.convert(dest)
        finally:
            cv.close()
        if out_path:
            return str(out_path)
        with open(dest, "rb") as f:
            return f.read()


def pdf_to_excel(source, out_path=None):
    """Extract tables (or text lines) from PDF into an XLSX workbook.

    Accepts bytes or a disk path; with out_path the workbook is written
    there and the path returned, otherwise XLSX bytes are returned.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Extracted Data"
    row_idx = 1

    pdf_ctx = pdfplumber.open(str(source)) if isinstance(source, (str, os.PathLike)) else pdfplumber.open(io.BytesIO(source))
    with pdf_ctx as pdf:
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

    if out_path:
        wb.save(str(out_path))
        return str(out_path)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def pdf_to_text(source, as_html: bool = False, out_path=None) -> Tuple[bytes, str, str]:
    """Extract text or HTML from PDF (bytes or disk path input)."""
    doc = _open_source(source)
    parts = []
    for i, page in enumerate(doc):
        if as_html:
            parts.append(f"<div class='page' data-page='{i+1}'>\n{page.get_text('html')}\n</div>")
        else:
            parts.append(f"--- Page {i+1} ---\n{page.get_text('text')}")
    doc.close()
    content = "\n\n".join(parts).encode("utf-8")
    fname, mtype = ("extracted.html", "text/html") if as_html else ("extracted.txt", "text/plain")
    if out_path:
        with open(str(out_path), "wb") as f:
            f.write(content)
        return str(out_path), fname, mtype
    return content, fname, mtype


def text_or_docx_to_pdf(source, filename: str, out_path=None):
    """Convert .txt or .docx (or legacy .doc via LibreOffice) to PDF.

    Source may be bytes or a disk path; with out_path the PDF is written
    straight there and the path returned, otherwise PDF bytes are returned.
    """
    lines: list = []
    lower_name = filename.lower()
    ole_magic = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    is_path = isinstance(source, (str, os.PathLike))
    if is_path:
        with open(str(source), "rb") as _f:
            header = _f.read(8)
    else:
        header = bytes(source)[:8]
    is_legacy_doc = lower_name.endswith(".doc") or header == ole_magic

    # Full-fidelity path for Word files when LibreOffice is available
    # (preserves images, styles, tables). Falls back to the basic renderer.
    if lower_name.endswith((".docx", ".doc")) or is_legacy_doc:
        if _find_soffice():
            office_name = filename
            if not lower_name.endswith((".docx", ".doc")):
                office_name = "input.docx" if header[:2] == b"PK" else "input.doc"
            try:
                return office_to_pdf(source, office_name, out_path=out_path)
            except Exception as exc:
                log.warning("LibreOffice Word conversion failed, using basic renderer: %s", exc)
        if is_legacy_doc:
            raise ValueError(
                "Legacy .doc files need LibreOffice on the server (not available/failing). "
                "Please save the file as .docx and try again."
            )

    if lower_name.endswith(".docx"):
        from docx.table import Table as DocxTable
        from docx.text.paragraph import Paragraph as DocxParagraph

        doc = Document(str(source)) if is_path else Document(io.BytesIO(source))
        blip_tag = "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
        embed_attr = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"

        def para_images(para):
            found = []
            for blip in para._p.iter(blip_tag):
                rid = blip.get(embed_attr)
                if not rid:
                    continue
                try:
                    blob = doc.part.related_parts[rid].blob
                    with Image.open(io.BytesIO(blob)) as im:
                        iw, ih = im.size
                except Exception:
                    continue
                found.append(("image", blob, iw, ih))
            return found

        # Walk body children in document order so tables stay in place.
        for child in doc.element.body.iterchildren():
            if child.tag.endswith("}p"):
                para = DocxParagraph(child, doc)
                text = para.text
                style_name = para.style.name if para.style is not None else ""
                if text.strip() and style_name.lower().startswith("list"):
                    text = "• " + text
                lines.append(text)
                lines.extend(para_images(para))
            elif child.tag.endswith("}tbl"):
                table = DocxTable(child, doc)
                for row in table.rows:
                    cells = [" ".join(p.text for p in cell.paragraphs).strip() for cell in row.cells]
                    lines.append(" | ".join(cells))
                lines.append("")
    else:
        # .txt: when LibreOffice is available, wrap lines into a DOCX and
        # convert through it so complex-script shaping (Bengali conjuncts)
        # is rendered correctly. Falls back to the basic renderer below.
        if _find_soffice():
            try:
                _doc = Document()
                if is_path:
                    with open(str(source), encoding="utf-8", errors="replace") as _f:
                        _lines = _f.read().splitlines() or [""]
                else:
                    _lines = source.decode("utf-8", errors="replace").splitlines() or [""]
                for _line in _lines:
                    _doc.add_paragraph(_line)
                _buf = io.BytesIO()
                _doc.save(_buf)
                return office_to_pdf(_buf.getvalue(), "input.docx", out_path=out_path)
            except Exception as exc:
                log.warning("txt via LibreOffice failed, using basic renderer: %s", exc)
        if is_path:
            with open(str(source), encoding="utf-8", errors="replace") as _f:
                lines = _f.read().splitlines()
        else:
            lines = source.decode("utf-8", errors="replace").splitlines()

    # Use a Unicode font when available (Nirmala UI on Windows covers
    # Bengali/Devanagari etc.); the built-in Helvetica (WinAnsi) destroys
    # non-Latin text. Fall back to Helvetica if registration fails.
    font_name = "Helvetica"
    font_candidates = [
        (os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "Nirmala.ttc"), 0),
        ("/usr/share/fonts/truetype/noto/NotoSansBengali-Regular.ttf", None),
        ("/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf", None),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", None),
    ]
    for font_path, subfont_index in font_candidates:
        if not os.path.isfile(font_path):
            continue
        try:
            if "BodyFont" not in pdfmetrics.getRegisteredFontNames():
                kwargs = {} if subfont_index is None else {"subfontIndex": subfont_index}
                pdfmetrics.registerFont(TTFont("BodyFont", font_path, **kwargs))
            font_name = "BodyFont"
            break
        except Exception as exc:
            log.warning("Could not register %s (%s); trying next font.", font_path, exc)

    if out_path:
        buf = None
        c = canvas.Canvas(str(out_path), pagesize=A4)
    else:
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=A4)
    width, height = A4
    font_size = 11
    max_width = width - 100  # 50pt margins each side

    def wrap(line: str) -> List[str]:
        if not line:
            return [""]
        out: List[str] = []
        cur = ""
        for word in line.split(" "):
            while pdfmetrics.stringWidth(word, font_name, font_size) > max_width:
                cut = 1
                while cut <= len(word) and pdfmetrics.stringWidth(word[:cut], font_name, font_size) <= max_width:
                    cut += 1
                cut = max(1, cut - 1)
                if cur:
                    out.append(cur)
                    cur = ""
                out.append(word[:cut])
                word = word[cut:]
            trial = word if not cur else cur + " " + word
            if pdfmetrics.stringWidth(trial, font_name, font_size) <= max_width:
                cur = trial
            else:
                out.append(cur)
                cur = word
        if cur or not out:
            out.append(cur)
        return out

    y = height - 50
    c.setFont(font_name, font_size)
    for line in lines:
        if isinstance(line, tuple):  # ("image", blob, native_w, native_h)
            _, blob, iw, ih = line
            scale = min(1.0, max_width / iw) if iw else 1.0
            dw, dh = iw * scale, ih * scale
            if dh > 700:
                dw *= 700 / dh
                dh = 700
            if dh > 0 and y - dh < 50:
                c.showPage()
                c.setFont(font_name, font_size)
                y = height - 50
            try:
                c.drawImage(ImageReader(io.BytesIO(blob)), 50, y - dh, width=dw, height=dh,
                            preserveAspectRatio=True, mask="auto")
            except Exception as exc:
                log.warning("docx image draw skipped: %s", exc)
            y -= dh + 10
            continue
        for wrapped in wrap(line):
            if y < 50:
                c.showPage()
                c.setFont(font_name, font_size)
                y = height - 50
            c.drawString(50, y, wrapped)
            y -= 16
    c.save()
    if out_path:
        return str(out_path)
    return buf.getvalue()


def watermark_pdf(
    source,
    text: str = "CONFIDENTIAL",
    opacity: float = 0.25,
    font_size: int = 48,
    angle: int = 0,
    out_path=None,
):
    """Add a text watermark to every page of a PDF."""
    doc = _open_source(source)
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
    saved = _save_doc(doc, out_path, garbage=3, deflate=True)
    doc.close()
    return saved


def add_page_numbers(
    source,
    position: str = "bottom-center",
    start_num: int = 1,
    fmt: str = "{n} / {total}",
    out_path=None,
):
    """Add page numbers to every page."""
    doc = _open_source(source)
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
    saved = _save_doc(doc, out_path, garbage=3, deflate=True)
    doc.close()
    return saved


def protect_pdf(source, password: str, out_path=None):
    """Encrypt PDF with AES-256 password."""
    reader = PdfReader(str(source)) if isinstance(source, (str, os.PathLike)) else PdfReader(io.BytesIO(source))
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.encrypt(password, algorithm="AES-256")
    if out_path:
        with open(str(out_path), "wb") as f:
            writer.write(f)
        return str(out_path)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def unlock_pdf(source, password: str, out_path=None):
    """Remove password from an encrypted PDF."""
    reader = PdfReader(str(source)) if isinstance(source, (str, os.PathLike)) else PdfReader(io.BytesIO(source))
    if reader.is_encrypted:
        res = reader.decrypt(password)
        if res == 0:
            raise ValueError("Incorrect password for this PDF.")
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    if out_path:
        with open(str(out_path), "wb") as f:
            writer.write(f)
        return str(out_path)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def repair_pdf(source, out_path=None):
    """Attempt to repair/rebuild a damaged PDF."""
    doc = _open_source(source)
    saved = _save_doc(doc, out_path, garbage=4, deflate=True, clean=True)
    doc.close()
    return saved


def extract_images(source, out_path=None):
    """Extract all embedded images from a PDF into a ZIP archive."""
    doc = _open_source(source)
    zip_target = out_path or io.BytesIO()
    seen = set()
    count = 0
    with zipfile.ZipFile(zip_target, "w", zipfile.ZIP_DEFLATED) as zf:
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
    return str(out_path) if out_path else zip_target.getvalue()


def crop_pdf(
    source, top: float = 0, right: float = 0, bottom: float = 0, left: float = 0, out_path=None
):
    """Crop margins (in points) from all pages."""
    doc = _open_source(source)
    for page in doc:
        r = page.rect
        new_rect = fitz.Rect(
            r.x0 + left,
            r.y0 + top,
            max(r.x0 + left + 10, r.x1 - right),
            max(r.y0 + top + 10, r.y1 - bottom),
        )
        page.set_cropbox(new_rect)
    saved = _save_doc(doc, out_path, garbage=3, deflate=True)
    doc.close()
    return saved


def _find_tesseract_cmd() -> Optional[str]:
    """Locate the tesseract binary: PATH first, then standard Windows install dirs.

    The fallback matters when the server was started from a shell/process whose
    PATH predates the Tesseract installation (common after winget install).
    """
    found = shutil.which("tesseract")
    if found:
        return found
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        os.path.join(local, "Programs", "Tesseract-OCR", "tesseract.exe") if local else "",
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return None


def _ensure_user_tessdata_for_ben(lang: str) -> None:
    """Point tesseract at the per-user tessdata dir for Bengali if present.

    The standard install dir is not writable by non-admin users, so
    ben.traineddata lives under %LOCALAPPDATA%\\Tesseract-OCR\\tessdata.
    TESSDATA_PREFIX (user env) normally handles this; set it here too for
    server processes started before that env var existed.
    """
    if "ben" not in lang or os.environ.get("TESSDATA_PREFIX"):
        return
    local = os.environ.get("LOCALAPPDATA", "")
    if not local:
        return
    base = os.path.join(local, "Tesseract-OCR")
    if os.path.isfile(os.path.join(base, "tessdata", "ben.traineddata")):
        # TESSDATA_PREFIX must point AT the tessdata directory itself.
        os.environ["TESSDATA_PREFIX"] = os.path.join(base, "tessdata")


def ocr_pdf(source, lang: str = "eng", out_path=None) -> Tuple[bytes, str, str]:
    """Extract text from scanned PDF using pytesseract if available, else PyMuPDF text."""
    doc = _open_source(source)
    parts = []
    tesseract_cmd = _find_tesseract_cmd()
    try:
        import pytesseract

        has_tess = tesseract_cmd is not None
        if has_tess:
            # pytesseract 0.3.x takes the binary path via this module attribute.
            pytesseract.pytesseract.tesseract_cmd = tesseract_cmd
        if not has_tess:
            log.warning("pytesseract installed but 'tesseract' binary not found; OCR unavailable.")
    except ImportError:
        has_tess = False
        log.warning("pytesseract not installed; OCR unavailable.")

    for i, page in enumerate(doc):
        text = page.get_text("text").strip()
        if not text and has_tess:
            _ensure_user_tessdata_for_ben(lang)
            pix = page.get_pixmap(dpi=200)
            img = Image.open(io.BytesIO(pix.tobytes("png")))
            text = pytesseract.image_to_string(img, lang=lang, timeout=180).strip()
        elif not text:
            # Scanned page with no embedded text and no OCR available:
            # say so instead of silently returning a blank page.
            text = "[No embedded text on this page and OCR is unavailable (install pytesseract and the tesseract binary).]"
        parts.append(f"--- Page {i+1} ---\n{text}")
    doc.close()
    content = "\n\n".join(parts).encode("utf-8")
    if out_path:
        with open(str(out_path), "wb") as f:
            f.write(content)
        return str(out_path), "ocr_extracted.txt", "text/plain"
    return content, "ocr_extracted.txt", "text/plain"


def ocr_pdf_to_searchable_pdf(source, lang: str = "eng", out_path=None):
    """OCR scanned pages and add an invisible text layer (searchable PDF).

    Pages that already have embedded text are kept unchanged. The original
    page appearance is preserved; recognized words are inserted invisibly
    (render_mode=3) at their detected positions.
    """
    doc = _open_source(source)
    if doc.needs_pass:
        doc.close()
        raise ValueError("This PDF is password-protected. Use the Unlock tool first.")
    pages_needing_ocr = [p for p in doc if len(p.get_text("text").strip()) < 20]

    pytesseract = None
    tesseract_cmd = _find_tesseract_cmd()
    if pages_needing_ocr:
        try:
            import pytesseract as _pt

            if tesseract_cmd is None:
                doc.close()
                raise ValueError(
                    "OCR is unavailable on the server (tesseract binary not found). "
                    "Install Tesseract OCR and try again."
                )
            _pt.pytesseract.tesseract_cmd = tesseract_cmd
            pytesseract = _pt
        except ImportError as exc:
            doc.close()
            raise ValueError(
                "OCR is unavailable on the server (pytesseract not installed)."
            ) from exc
        _ensure_user_tessdata_for_ben(lang)

    # Unicode font for invisible Bengali text (Helvetica/WinAnsi cannot encode it).
    bn_fontfile = None
    for cand in (
        os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "Nirmala.ttc"),
        "/usr/share/fonts/truetype/noto/NotoSansBengali-Regular.ttf",
    ):
        if os.path.isfile(cand):
            bn_fontfile = cand
            break

    for page in pages_needing_ocr:
        pix = page.get_pixmap(dpi=300)
        img = Image.open(io.BytesIO(pix.tobytes("png")))
        data = pytesseract.image_to_data(
            img, lang=lang, output_type=pytesseract.Output.DICT, timeout=180
        )
        scale_x = page.rect.width / pix.width if pix.width else 1.0
        scale_y = page.rect.height / pix.height if pix.height else 1.0
        for i, raw_word in enumerate(data["text"]):
            word = raw_word.strip()
            if not word:
                continue
            try:
                if float(data["conf"][i]) < 0:
                    continue
            except Exception:
                continue
            x = data["left"][i] * scale_x
            y_base = (data["top"][i] + data["height"][i]) * scale_y
            fontsize = max(4.0, data["height"][i] * scale_y * 0.9)
            use_bn = bn_fontfile and any("\u0980" <= c <= "\u09ff" for c in word)
            try:
                if use_bn:
                    page.insert_text(
                        fitz.Point(x, y_base), word, fontsize=fontsize,
                        fontname="NirmalaUI", fontfile=bn_fontfile, render_mode=3,
                    )
                else:
                    page.insert_text(
                        fitz.Point(x, y_base), word, fontsize=fontsize,
                        fontname="helv", render_mode=3,
                    )
            except Exception:
                try:
                    page.insert_text(
                        fitz.Point(x, y_base), word, fontsize=fontsize,
                        fontname="helv", render_mode=3,
                    )
                except Exception as exc:
                    log.warning("searchable-ocr: word insert skipped: %s", exc)

    saved = _save_doc(doc, out_path, garbage=3, deflate=True)
    doc.close()
    return saved


def summarize_pdf(source, max_sentences: int = 5) -> Tuple[bytes, str, str]:
    """Summary: LLM (local/Gemini) when configured, else offline extractive.

    Extractive mode ranks sentences by word frequency (EN/BN) and works
    fully offline. Returns (txt_bytes, filename, media_type).
    """
    doc = _open_source(source)
    page_count = len(doc)
    full_text = "\n".join(page.get_text("text") for page in doc)
    doc.close()
    normalized = " ".join(full_text.split())
    if len(normalized) < 100:
        raise ValueError(
            "Not enough readable text to summarize. "
            "If this is a scanned PDF, run OCR first and summarize the OCR output."
        )
    # LLM mode first when a local LLM or Gemini key is configured.
    llm_prompt = (
        f"Summarize the following document in at most {max(1, min(20, int(max_sentences)))} sentences. "
        "Write the summary in the same language as the document. Be accurate and concise.\n\n"
        + normalized[:100000]
    )
    llm_text = None
    llm_mode = None
    if os.environ.get("PDFM_LLM_BASE_URL"):
        try:
            llm_text = _call_local_llm(llm_prompt)
            llm_mode = f"local LLM ({os.environ.get('PDFM_LLM_MODEL', 'qwen3:4b')})"
        except Exception as exc:
            log.warning("Summarize via local LLM failed, falling back to extractive: %s", exc)
    if not llm_text and os.environ.get("GEMINI_API_KEY"):
        try:
            llm_text = _call_gemini(llm_prompt)
            llm_mode = f"Gemini ({os.environ.get('PDFM_GEMINI_MODEL', 'gemini-2.0-flash')})"
        except Exception as exc:
            log.warning("Summarize via Gemini failed, falling back to extractive: %s", exc)
    if llm_text:
        header = (
            f"Summary ({llm_mode})\n"
            f"Pages: {page_count} · Words: {len(normalized.split())}\n\n"
        )
        return (header + llm_text).encode("utf-8"), "summary.txt", "text/plain"

    sentences = [s.strip() for s in re.split(r"(?<=[.!?\u0964])\s+", normalized) if len(s.strip()) >= 25]
    if len(sentences) < 2:
        raise ValueError("Not enough sentences found to summarize this document.")

    stopwords = {
        "the", "a", "an", "and", "or", "but", "of", "to", "in", "on", "for", "with",
        "is", "are", "was", "were", "be", "been", "being", "this", "that", "these",
        "those", "it", "its", "as", "at", "by", "from", "into", "than", "then",
        "there", "here", "which", "who", "whom", "what", "when", "where", "how",
        "all", "any", "each", "other", "some", "such", "only", "own", "same",
        "so", "too", "very", "can", "will", "just", "should", "now",
    }
    tokens = re.findall(r"[A-Za-z\u0980-\u09FF]{3,}", normalized.lower())
    freq = Counter(t for t in tokens if t not in stopwords)
    if not freq:
        raise ValueError("Could not analyze the text for summarization.")

    def score(sentence: str) -> float:
        words = [w for w in re.findall(r"[A-Za-z\u0980-\u09FF]{3,}", sentence.lower()) if w not in stopwords]
        if not words:
            return 0.0
        return sum(freq[w] for w in words) / math.sqrt(len(words))

    ranked = sorted(range(len(sentences)), key=lambda i: score(sentences[i]), reverse=True)
    chosen = sorted(ranked[: max(1, min(20, int(max_sentences)))])
    word_total = len(normalized.split())
    header = (
        f"Summary (offline extractive)\n"
        f"Pages: {page_count} · Words: {word_total} · "
        f"Sentences picked: {len(chosen)} of {len(sentences)}\n\n"
    )
    body = "\n".join(f"• {sentences[i]}" for i in chosen)
    return (header + body).encode("utf-8"), "summary.txt", "text/plain"


# ---------------------------------------------------------------------------
# RAG chat over a PDF: chunk -> TF-IDF retrieval -> answer.
# Answer backend priority: local OpenAI-compatible LLM (Ollama etc. via
# PDFM_LLM_BASE_URL) -> Gemini API (GEMINI_API_KEY) -> offline extractive.
# Retrieval is always local TF-IDF (no embeddings model needed).
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[A-Za-z\u0980-\u09FF]{2,}")


def _tokenize(text: str) -> List[str]:
    return _TOKEN_RE.findall(text.lower())


def _extract_chunks(source, is_path: bool = False, chunk_words: int = 180, overlap: int = 40):
    """Split extracted per-page text into overlapping word chunks.

    With is_path=True the PDF is opened by filename (memory-mapped), so
    arbitrarily large files don't need to fit in RAM. Returns
    (chunks, total_chars, page_count).
    """
    doc = fitz.open(source) if is_path else fitz.open(stream=source, filetype="pdf")
    if doc.needs_pass:
        doc.close()
        raise ValueError("This PDF is password-protected. Use the Unlock tool first.")
    chunks = []
    total_chars = 0
    page_count = len(doc)
    for page_no, page in enumerate(doc, start=1):
        text = " ".join(page.get_text("text").split())
        total_chars += len(text)
        if not text:
            continue
        words = text.split()
        if len(words) <= chunk_words:
            chunks.append({"page": page_no, "text": text})
            continue
        step = max(1, chunk_words - overlap)
        for start in range(0, len(words), step):
            part = words[start:start + chunk_words]
            if part:
                chunks.append({"page": page_no, "text": " ".join(part)})
            if start + chunk_words >= len(words):
                break
    doc.close()
    return chunks, total_chars, page_count


def _tfidf_index(chunks):
    """Return (idf dict, per-chunk tfidf vectors, per-chunk L2 norms)."""
    n = len(chunks)
    df = Counter()
    tokenized = []
    for chunk in chunks:
        toks = _tokenize(chunk["text"])
        tokenized.append(Counter(toks))
        for term in set(toks):
            df[term] += 1
    idf = {t: math.log((n + 1) / (c + 1)) + 1.0 for t, c in df.items()}
    vectors, norms = [], []
    default_idf = math.log(n + 1) + 1.0
    for counts in tokenized:
        vec = {t: (1.0 + math.log(c)) * idf.get(t, default_idf) for t, c in counts.items()}
        vectors.append(vec)
        norms.append(math.sqrt(sum(v * v for v in vec.values())) or 1.0)
    return idf, vectors, norms, default_idf


def _embed_base():
    base = os.environ.get("PDFM_EMBED_BASE_URL") or os.environ.get("PDFM_LLM_BASE_URL") or ""
    return base.rstrip("/")


def _embed_post(url: str, payload: dict):
    timeout = float(os.environ.get("PDFM_LLM_TIMEOUT", "120"))
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _embed_one(text: str):
    """Embed one text. Tries Ollama /api/embed, legacy /api/embeddings, then
    OpenAI-compatible /embeddings. Returns None if all fail/empty."""
    base = _embed_base()
    if not base:
        return None
    model = os.environ.get("PDFM_EMBED_MODEL", "nomic-embed-text")
    origin = base[:-3] if base.endswith("/v1") else base
    # New Ollama native API (batch-capable; legacy /api/embeddings returns []
    # on recent Ollama versions, so it is only a fallback with validation).
    try:
        data = _embed_post(origin + "/api/embed", {"model": model, "input": text})
        embs = data.get("embeddings") or []
        if embs and embs[0]:
            return embs[0]
    except Exception:
        pass
    try:
        data = _embed_post(origin + "/api/embeddings", {"model": model, "input": text})
        emb = data.get("embedding") or []
        if emb:
            return emb
    except Exception:
        pass
    try:
        data = _embed_post(base + "/embeddings", {"model": model, "input": text})
        return data["data"][0]["embedding"]
    except Exception:
        return None


def _embed_texts(texts):
    """Embed all texts (one batch call when possible), or None if unavailable."""
    base = _embed_base()
    if not base:
        return None
    max_chunks = int(os.environ.get("PDFM_EMBED_MAX_CHUNKS", "1000"))
    if len(texts) > max_chunks:
        log.warning("Skipping semantic embeddings for %d chunks (cap %d).", len(texts), max_chunks)
        return None
    model = os.environ.get("PDFM_EMBED_MODEL", "nomic-embed-text")
    origin = base[:-3] if base.endswith("/v1") else base
    try:
        data = _embed_post(origin + "/api/embed", {"model": model, "input": list(texts)})
        embs = data.get("embeddings") or []
        if len(embs) == len(texts) and all(embs):
            return embs
    except Exception:
        pass
    try:
        out = [_embed_one(t) for t in texts]
        return out if all(out) else None
    except Exception as exc:
        log.warning("Embeddings unavailable, TF-IDF only: %s", exc)
        return None


def _cosine(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


def _retrieve(chunks, idf, vectors, norms, default_idf, question: str, top_k: int = 5,
              embeddings=None, query_embedding=None):
    q_counts = Counter(_tokenize(question))
    if not q_counts and query_embedding is None:
        return []
    q_vec = {t: (1.0 + math.log(c)) * idf.get(t, default_idf) for t, c in q_counts.items()}
    q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0
    scored = []
    for i, vec in enumerate(vectors):
        dot = sum(q_vec[t] * vec[t] for t in q_vec.keys() & vec.keys())
        tfidf_score = dot / (q_norm * norms[i]) if dot else 0.0
        score = tfidf_score
        if embeddings is not None and query_embedding is not None and embeddings[i]:
            dense = _cosine(embeddings[i], query_embedding)
            score = 0.5 * tfidf_score + 0.5 * max(0.0, dense)
        if score > 0:
            scored.append((score, i))
    scored.sort(reverse=True)
    return [(chunks[i], s) for s, i in scored[:top_k]]


def _llm_prompt(question: str, hits, history) -> str:
    def label(c):
        return f"{c['doc']} p.{c['page']}" if c.get("doc") else f"p.{c['page']}"

    context = "\n\n".join(f"[{label(c)}] {c['text']}" for c, _ in hits)
    hist = ""
    if history:
        turns = []
        for turn in history[-3:]:
            if isinstance(turn, dict):
                turns.append(f"Q: {turn.get('question', '')}\nA: {turn.get('answer', '')}")
        if turns:
            hist = "Previous conversation:\n" + "\n".join(turns) + "\n\n"
    return (
        "You answer questions about a document using ONLY the context passages below. "
        "Cite sources like [p.3]. If the context does not contain the answer, say so honestly "
        "instead of guessing. Answer in the same language as the user's question.\n\n"
        f"{hist}Context:\n{context}\n\nQuestion: {question}"
    )


def _call_local_llm(prompt: str) -> str:
    base = os.environ["PDFM_LLM_BASE_URL"].rstrip("/")
    model = os.environ.get("PDFM_LLM_MODEL", "qwen3:4b")
    timeout = float(os.environ.get("PDFM_LLM_TIMEOUT", "120"))
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "options": {"temperature": 0.3},
    }
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"].strip()


def _call_gemini(prompt: str) -> str:
    key = os.environ["GEMINI_API_KEY"]
    model = os.environ.get("PDFM_GEMINI_MODEL", "gemini-2.0-flash")
    timeout = float(os.environ.get("PDFM_LLM_TIMEOUT", "120"))
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.3},
    }
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    parts = data["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts).strip()


def _retrieve_for_index(index, question: str, top_k: int = 5):
    query_embedding = None
    if index.get("embeddings"):
        try:
            query_embedding = _embed_one(question)
        except Exception as exc:
            log.warning("Query embedding failed, TF-IDF only: %s", exc)
    return _retrieve(
        index["chunks"], index["idf"], index["vectors"], index["norms"],
        index["default_idf"], question, top_k=top_k,
        embeddings=index.get("embeddings"), query_embedding=query_embedding,
    )


def prepare_hits(labeled_indexes, question: str, top_k: int = 5):
    """Retrieve across [(label_or_None, index), ...], merged by score."""
    merged = []
    for label, index in labeled_indexes:
        for chunk, score in _retrieve_for_index(index, question, top_k=top_k):
            merged.append(({**chunk, "doc": label} if label else chunk, score))
    merged.sort(key=lambda x: -x[1])
    return merged[:top_k]


def answer_with_index(index, question: str, history=None, top_k: int = 5) -> dict:
    """RAG answer from a prepared index. Returns {answer, sources, mode}.

    Generation priority: local LLM (PDFM_LLM_BASE_URL) ->
    Gemini (GEMINI_API_KEY) -> offline extractive.
    """
    question = (question or "").strip()
    if not question:
        raise ValueError("Please enter a question.")
    hits = _retrieve_for_index(index, question, top_k=top_k)
    return _generate_from_hits(question, hits, history)


def answer_multi_doc(labeled_indexes, question: str, history=None, top_k: int = 5) -> dict:
    """RAG over multiple indexed documents [(label, index), ...]."""
    question = (question or "").strip()
    if not question:
        raise ValueError("Please enter a question.")
    hits = prepare_hits(labeled_indexes, question, top_k=top_k)
    return _generate_from_hits(question, hits, history)


def sources_from_hits(hits) -> list:
    sources = []
    for c, s in hits:
        entry = {"page": c["page"], "score": round(s, 3), "snippet": c["text"][:240]}
        if c.get("doc"):
            entry["doc"] = c["doc"]
        sources.append(entry)
    return sources


def _generate_from_hits(question: str, hits, history=None) -> dict:
    sources = sources_from_hits(hits)

    if not hits:
        return {
            "answer": "I could not find any passage in this document relevant to your question.",
            "sources": [],
            "mode": "offline (no relevant passage)",
        }

    prompt = _llm_prompt(question, hits, history or [])
    mode = None
    answer = None
    errors = []
    if os.environ.get("PDFM_LLM_BASE_URL"):
        try:
            answer = _call_local_llm(prompt)
            mode = f"local LLM ({os.environ.get('PDFM_LLM_MODEL', 'qwen3:4b')})"
        except Exception as exc:
            errors.append(f"local LLM: {exc}")
            log.warning("Local LLM call failed, falling back: %s", exc)
    if answer is None and os.environ.get("GEMINI_API_KEY"):
        try:
            answer = _call_gemini(prompt)
            mode = f"Gemini ({os.environ.get('PDFM_GEMINI_MODEL', 'gemini-2.0-flash')})"
        except Exception as exc:
            errors.append(f"Gemini: {exc}")
            log.warning("Gemini call failed, falling back: %s", exc)
    if answer is None:
        def _lbl(c):
            return f"{c['doc']} p.{c['page']}" if c.get("doc") else f"p.{c['page']}"

        parts = [f"[{_lbl(c)}] {c['text']}" for c, _ in hits[:3]]
        answer = "Most relevant passages from the document:\n\n" + "\n\n".join(parts)
        mode = "offline (TF-IDF extractive)" + (f" [LLM unavailable: {errors[0]}]" if errors else "")
    return {"answer": answer, "sources": sources, "mode": mode}


def _stream_local_llm(prompt: str):
    """Yield text pieces from a local OpenAI-compatible streaming endpoint."""
    base = os.environ["PDFM_LLM_BASE_URL"].rstrip("/")
    model = os.environ.get("PDFM_LLM_MODEL", "qwen3:4b")
    timeout = float(os.environ.get("PDFM_LLM_TIMEOUT", "120"))
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
        "options": {"temperature": 0.3},
    }
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            chunk = line[5:].strip()
            if chunk == "[DONE]":
                break
            try:
                content = json.loads(chunk)["choices"][0]["delta"].get("content") or ""
            except Exception:
                continue
            if content:
                yield content


def _stream_gemini(prompt: str):
    """Yield text pieces from Gemini streamGenerateContent (SSE)."""
    key = os.environ["GEMINI_API_KEY"]
    model = os.environ.get("PDFM_GEMINI_MODEL", "gemini-2.0-flash")
    timeout = float(os.environ.get("PDFM_LLM_TIMEOUT", "120"))
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}"
        f":streamGenerateContent?alt=sse&key={key}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.3},
    }
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            try:
                data = json.loads(line[5:].strip())
                parts = data["candidates"][0]["content"]["parts"]
                text = "".join(p.get("text", "") for p in parts)
            except Exception:
                continue
            if text:
                yield text


def stream_answer(question: str, hits, history=None):
    """Yield {type: mode|token|error, ...} events for a RAG answer.

    Backend priority mirrors _generate_from_hits: local LLM (streaming) ->
    Gemini (streaming) -> offline extractive chunks. A backend that fails
    before its first token falls through to the next.
    """
    if not hits:
        yield {"type": "mode", "mode": "offline (no relevant passage)"}
        yield {"type": "token", "text": "I could not find any passage in this document relevant to your question."}
        return
    prompt = _llm_prompt(question, hits, history or [])

    if os.environ.get("PDFM_LLM_BASE_URL"):
        gen = _stream_local_llm(prompt)
        try:
            first = next(gen)
        except StopIteration:
            first = None
            log.warning("Local LLM stream returned empty response")
        except Exception as exc:
            first = None
            log.warning("Local LLM stream failed, falling back: %s", exc)
        if first is not None:
            yield {"type": "mode", "mode": f"local LLM ({os.environ.get('PDFM_LLM_MODEL', 'qwen3:4b')})"}
            yield {"type": "token", "text": first}
            try:
                for piece in gen:
                    if piece:
                        yield {"type": "token", "text": piece}
            except Exception as exc:
                yield {"type": "error", "text": f" (stream interrupted: {exc})"}
            return
    if os.environ.get("GEMINI_API_KEY"):
        gen = _stream_gemini(prompt)
        try:
            first = next(gen)
        except StopIteration:
            first = None
            log.warning("Gemini stream returned empty response")
        except Exception as exc:
            first = None
            log.warning("Gemini stream failed, falling back: %s", exc)
        if first is not None:
            yield {"type": "mode", "mode": f"Gemini ({os.environ.get('PDFM_GEMINI_MODEL', 'gemini-2.0-flash')})"}
            yield {"type": "token", "text": first}
            try:
                for piece in gen:
                    if piece:
                        yield {"type": "token", "text": piece}
            except Exception as exc:
                yield {"type": "error", "text": f" (stream interrupted: {exc})"}
            return
    # Offline extractive, streamed in chunks.
    def _lbl(c):
        return f"{c['doc']} p.{c['page']}" if c.get("doc") else f"p.{c['page']}"

    parts = [f"[{_lbl(c)}] {c['text']}" for c, _ in hits[:3]]
    answer = "Most relevant passages from the document:\n\n" + "\n\n".join(parts)
    yield {"type": "mode", "mode": "offline (TF-IDF extractive)"}
    for i in range(0, len(answer), 60):
        yield {"type": "token", "text": answer[i:i + 60]}


def build_chat_index(chunks) -> dict:
    idf, vectors, norms, default_idf = _tfidf_index(chunks)
    embeddings = _embed_texts([c["text"] for c in chunks])
    return {"chunks": chunks, "idf": idf, "vectors": vectors, "norms": norms,
            "default_idf": default_idf, "embeddings": embeddings}


def build_chat_index_from_pdf(source, is_path: bool = False):
    """Extract chunks and build a TF-IDF index. Returns (index, page_count, chunk_count)."""
    chunks, total_chars, page_count = _extract_chunks(source, is_path=is_path)
    if total_chars < 100 or not chunks:
        raise ValueError(
            "No readable text found in this PDF. If it is scanned, run OCR first "
            "and chat with the OCR output PDF/text."
        )
    return build_chat_index(chunks), page_count, len(chunks)


def answer_pdf_question(source, question: str, history=None, top_k: int = 5, is_path: bool = False) -> dict:
    """Stateless RAG over a PDF (bytes or path; builds a throwaway index per call)."""
    index, _, _ = build_chat_index_from_pdf(source, is_path=is_path)
    return answer_with_index(index, question, history=history, top_k=top_k)


_CHAT_INDEX_CACHE: "OrderedDict[str, dict]" = OrderedDict()
_CHAT_INDEX_LOCK = threading.Lock()


def _chat_cache_max() -> int:
    return max(0, int(os.environ.get("PDFM_CHAT_CACHE_DOCS", "10")))


def cache_chat_index(index_path: str, index: dict) -> None:
    max_docs = _chat_cache_max()
    if max_docs <= 0:
        return
    with _CHAT_INDEX_LOCK:
        _CHAT_INDEX_CACHE.pop(index_path, None)
        _CHAT_INDEX_CACHE[index_path] = index
        while len(_CHAT_INDEX_CACHE) > max_docs:
            _CHAT_INDEX_CACHE.popitem(last=False)


def save_chat_index(index_path: str, index: dict) -> None:
    data = {
        "chunks": index["chunks"],
        "idf": index["idf"],
        "default_idf": index["default_idf"],
        "norms": index["norms"],
        "vectors": [{t: round(v, 4) for t, v in vec.items()} for vec in index["vectors"]],
        "embeddings": (
            [[round(float(x), 5) for x in emb] for emb in index["embeddings"]]
            if index.get("embeddings") else None
        ),
    }
    tmp_path = index_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp_path, index_path)


def load_chat_index(index_path: str) -> dict:
    with _CHAT_INDEX_LOCK:
        cached = _CHAT_INDEX_CACHE.get(index_path)
        if cached is not None:
            _CHAT_INDEX_CACHE.move_to_end(index_path)
            return cached
    with open(index_path, encoding="utf-8") as f:
        index = json.load(f)
    cache_chat_index(index_path, index)
    return index


def sign_pdf(
    source,
    sig_data_url: str,
    page_num: int = 1,
    pages: str = "",
    x_pct: float = 70.0,
    y_pct: float = 80.0,
    width_pct: float = 20.0,
    out_path=None,
):
    """Stamp a drawn/uploaded PNG signature onto a PDF page."""
    import base64

    if "," in sig_data_url:
        sig_data_url = sig_data_url.split(",", 1)[1]
    sig_bytes = base64.b64decode(sig_data_url)

    doc = _open_source(source)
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

    saved = _save_doc(doc, out_path, garbage=3, deflate=True)
    doc.close()
    return saved


def compare_pdfs(source1, source2, out_path=None):
    """Compare two PDFs line-by-line and return an HTML diff report.

    Inputs may be bytes or disk paths; with out_path the report is written
    there and the path returned, otherwise HTML bytes are returned.
    """
    import difflib

    d1 = _open_source(source1)
    d2 = _open_source(source2)
    t1 = [f"[Page {i+1}] {line}" for i, p in enumerate(d1) for line in p.get_text("text").splitlines()]
    t2 = [f"[Page {i+1}] {line}" for i, p in enumerate(d2) for line in p.get_text("text").splitlines()]
    d1.close()
    d2.close()

    html_diff = difflib.HtmlDiff(wrapcolumn=90).make_file(
        t1, t2, fromdesc="PDF 1 (Original)", todesc="PDF 2 (Modified)"
    )
    encoded = html_diff.encode("utf-8")
    if out_path:
        with open(str(out_path), "wb") as f:
            f.write(encoded)
        return str(out_path)
    return encoded


def redact_pdf(source, terms: str, out_path=None):
    """Permanently redact (black out) comma-separated text terms across all pages."""
    keywords = [t.strip() for t in terms.split(",") if t.strip()]
    if not keywords:
        raise ValueError("Please provide at least one text/term to redact.")
    doc = _open_source(source)
    for page in doc:
        for kw in keywords:
            for rect in page.search_for(kw):
                page.add_redact_annot(rect, fill=(0, 0, 0))
        page.apply_redactions()
    saved = _save_doc(doc, out_path, garbage=4, deflate=True)
    doc.close()
    return saved


def add_text_overlay(
    source,
    text: str = "OVERLAY",
    x: float = 100,
    y: float = 100,
    font_size: int = 12,
    font_color: Tuple[float, float, float] = (0, 0, 0),
    pages: str = "",
    out_path=None,
):
    """Add a text overlay to specified (or all) pages of a PDF.

    pages: comma-separated 1-based page numbers/ranges (e.g. '1-3, 5'). Empty = all pages.
    """
    doc = _open_source(source)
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
    saved = _save_doc(doc, out_path, garbage=3, deflate=True)
    doc.close()
    return saved


OFFICE_EXTS = {".pptx", ".xlsx", ".docx", ".doc", ".odp", ".ods", ".odt"}


def _find_soffice() -> Optional[str]:
    if os.name == "nt":
        # Prefer soffice.exe: soffice.com mangles quoted paths containing
        # spaces ("source file could not be loaded") on Windows.
        for cand in (
            r"C:\Program Files\LibreOffice\program\soffice.exe",
            r"C:\Program Files\LibreOffice\program\soffice.com",
        ):
            if os.path.isfile(cand):
                return cand
    for name in ("soffice", "libreoffice", "soffice.com"):
        found = shutil.which(name)
        if found:
            return found
    for cand in ("/usr/bin/soffice", "/usr/bin/libreoffice"):
        if os.path.isfile(cand):
            return cand
    return None


def _kill_process_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True, timeout=30,
        )
    else:
        try:
            os.killpg(os.getpgid(pid), 9)
        except Exception:
            pass


def _soffice_convert(source, ext: str, soffice: str, out_path=None):
    """Convert via headless LibreOffice with an isolated profile. Raises on failure."""
    import subprocess
    import tempfile

    timeout = int(os.environ.get("PDFM_OFFICE_TIMEOUT", "180"))
    with tempfile.TemporaryDirectory() as tmp:
        if isinstance(source, (str, os.PathLike)):
            src = str(source)
            stem = os.path.splitext(os.path.basename(src))[0] or "input"
        else:
            src = os.path.join(tmp, "input" + ext)
            with open(src, "wb") as f:
                f.write(source)
            stem = "input"
        profile = os.path.join(tmp, "profile")
        profile_url = "file:///" + profile.replace("\\", "/").replace(" ", "%20")
        log_path = os.path.join(tmp, "soffice.log")
        cmd = [
            soffice, "--headless", "--norestore",
            f"-env:UserInstallation={profile_url}",
            "--convert-to", "pdf", "--outdir", tmp, src,
        ]
        popen_kwargs = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True
        with open(log_path, "wb") as logf:
            proc = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, **popen_kwargs)
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_process_tree(proc.pid)
                try:
                    proc.wait(timeout=30)
                except Exception:
                    pass
                log.warning("LibreOffice conversion timed out after %ss", timeout)
        pdf_path = os.path.join(tmp, stem + ".pdf")
        if os.path.isfile(pdf_path) and os.path.getsize(pdf_path) > 0:
            try:
                check = fitz.open(pdf_path)
                pages = len(check)
                check.close()
                if pages > 0:
                    if out_path:
                        shutil.copyfile(pdf_path, str(out_path))
                        return str(out_path)
                    with open(pdf_path, "rb") as f:
                        return f.read()
            except Exception as exc:
                log.warning("LibreOffice produced an unreadable PDF: %s", exc)
        tail = ""
        try:
            tail = open(log_path, encoding="utf-8", errors="replace").read()[-400:]
        except Exception:
            pass
        raise RuntimeError(f"LibreOffice conversion failed. Log: {tail.strip()}")


def _pptx_to_pdf_fallback(source, out_path=None):
    """Best-effort PPTX rendering (text, filled shapes, pictures, tables).

    Used only when LibreOffice is unavailable/fails. Layout is approximate.
    """
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    prs = Presentation(str(source)) if isinstance(source, (str, os.PathLike)) else Presentation(io.BytesIO(source))
    emu = 12700  # EMU per point
    out = fitz.open()
    bn_fontfile = None
    nirmala = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "Nirmala.ttc")
    if os.path.isfile(nirmala):
        bn_fontfile = nirmala

    def shape_rect(shape):
        return fitz.Rect(shape.left / emu, shape.top / emu,
                         (shape.left + shape.width) / emu, (shape.top + shape.height) / emu)

    def draw_text(page, rect, text, base_size=14):
        if not text.strip() or rect.width <= 0 or rect.height <= 0:
            return
        size = max(6, min(base_size, rect.height / 2))
        use_bn = bn_fontfile and any("\u0980" <= c <= "\u09ff" for c in text)
        try:
            if use_bn:
                page.insert_textbox(rect, text, fontsize=size, fontname="NirmalaUI", fontfile=bn_fontfile)
            else:
                page.insert_textbox(rect, text, fontsize=size, fontname="helv")
        except Exception:
            try:
                page.insert_textbox(rect, text, fontsize=size, fontname="helv")
            except Exception as exc:
                log.warning("pptx fallback: text draw skipped: %s", exc)

    for slide in prs.slides:
        width = (prs.slide_width / emu) if prs.slide_width else 960
        height = (prs.slide_height / emu) if prs.slide_height else 540
        page = out.new_page(width=width, height=height)
        try:
            bg_fill = slide.background.fill
            if bg_fill.type is not None and str(bg_fill.type) == "MSO_THEME_COLOR.NOT_THEME_COLOR":
                pass
            if bg_fill.fore_color and bg_fill.fore_color.rgb is not None:
                rgb = bg_fill.fore_color.rgb
                page.draw_rect(page.rect, fill=(rgb[0] / 255, rgb[1] / 255, rgb[2] / 255), overlay=True)
        except Exception:
            pass
        for shape in slide.shapes:
            try:
                rect = shape_rect(shape)
                if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                    try:
                        page.insert_image(rect, stream=shape.image.blob)
                    except Exception as exc:
                        log.warning("pptx fallback: picture skipped: %s", exc)
                    continue
                if shape.has_table:
                    table = shape.table
                    col_ws = [c.width / emu for c in table.columns]
                    row_hs = [r.height / emu for r in table.rows]
                    y = rect.y0
                    for row, row_h in zip(table.rows, row_hs):
                        x = rect.x0
                        for cell, col_w in zip(row.cells, col_ws):
                            cell_rect = fitz.Rect(x, y, x + col_w, y + row_h)
                            page.draw_rect(cell_rect, color=(0, 0, 0), overlay=True)
                            draw_text(page, cell_rect, cell.text, base_size=10)
                            x += col_w
                        y += row_h
                    continue
                # Filled shape background
                try:
                    if shape.fill and shape.fill.fore_color and shape.fill.fore_color.rgb is not None:
                        rgb = shape.fill.fore_color.rgb
                        page.draw_rect(rect, fill=(rgb[0] / 255, rgb[1] / 255, rgb[2] / 255), overlay=True)
                except Exception:
                    pass
                if shape.has_text_frame:
                    size = 14
                    for para in shape.text_frame.paragraphs:
                        for run in para.runs:
                            if run.font and run.font.size:
                                size = run.font.size.pt
                                break
                        if size != 14:
                            break
                    draw_text(page, rect, shape.text_frame.text, base_size=size)
            except Exception as exc:
                log.warning("pptx fallback: shape skipped: %s", exc)
    if len(out) == 0:
        raise ValueError("No slides could be rendered from this PPTX file.")
    saved = _save_doc(out, out_path, garbage=3, deflate=True)
    out.close()
    return saved


def office_to_pdf(source, filename: str, out_path=None):
    """Convert PPTX/XLSX/DOCX/ODF to PDF.

    Primary path: headless LibreOffice (full fidelity). PPTX falls back to a
    built-in best-effort renderer when LibreOffice is unavailable/fails.
    """
    filename = filename or (os.path.basename(str(source)) if isinstance(source, (str, os.PathLike)) else "")
    ext = os.path.splitext(filename.lower())[1]
    if ext not in OFFICE_EXTS:
        raise ValueError(
            "Unsupported file type. Please upload PPTX, XLSX, DOCX, ODP, ODS or ODT."
        )
    soffice = _find_soffice()
    if soffice:
        try:
            return _soffice_convert(source, ext, soffice, out_path=out_path)
        except Exception as exc:
            log.warning("LibreOffice conversion failed (%s); %s", exc,
                        "trying PPTX fallback" if ext == ".pptx" else "no fallback available")
            if ext != ".pptx":
                raise ValueError(
                    "Could not convert this file to PDF (LibreOffice error). "
                    "Please check the file is not corrupted and try again."
                ) from exc
    if ext == ".pptx":
        try:
            return _pptx_to_pdf_fallback(source, out_path=out_path)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"Could not read this PPTX file. Error: {exc}") from exc
    raise ValueError(
        "Office-to-PDF requires LibreOffice installed on the server (not found). "
        "PPTX files can be converted without it."
    )


def batch_process(
    files: List[Tuple[str, bytes]],
    action: str = "compress",
    param: str = "",
    out_path=None,
):
    """Apply compress, watermark, protect, or repair to multiple PDFs and return a ZIP.

    Each item is (filename, bytes-or-path). With out_path the ZIP is written
    straight there (each piece via a temp file, streamed into the archive);
    otherwise ZIP bytes are returned.
    """
    import tempfile

    seen_names: set = set()
    zip_target = out_path or io.BytesIO()
    tmp_ctx = tempfile.TemporaryDirectory()
    tmp = tmp_ctx.__enter__()
    try:
        with zipfile.ZipFile(zip_target, "w", zipfile.ZIP_DEFLATED) as zf:
            for fname, data in files:
                piece = os.path.join(tmp, f"piece_{len(seen_names)}.pdf")
                if action == "compress":
                    compress_pdf(data, level=param or "medium", out_path=piece)
                elif action == "watermark":
                    watermark_pdf(data, text=param or "CONFIDENTIAL", out_path=piece)
                elif action == "protect":
                    if not param:
                        raise ValueError("Password is required for batch protect.")
                    protect_pdf(data, password=param, out_path=piece)
                else:
                    repair_pdf(data, out_path=piece)
                safe_name = os.path.basename(fname) or "unnamed.pdf"
                entry_name = f"processed_{safe_name}"
                # Deduplicate ZIP entry names (same basename uploaded twice).
                stem, dot, ext = entry_name.rpartition(".")
                counter = 2
                while entry_name in seen_names:
                    entry_name = f"{stem}_{counter}.{ext}" if dot else f"{entry_name}_{counter}"
                    counter += 1
                seen_names.add(entry_name)
                zf.write(piece, entry_name)
    finally:
        tmp_ctx.__exit__(None, None, None)
    return str(out_path) if out_path else zip_target.getvalue()
