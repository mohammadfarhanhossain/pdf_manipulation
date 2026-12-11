import io
import os
import tempfile
from typing import List

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from app import pdf_engine

app = FastAPI(title="PDF Manipulator — Unlimited Python PDF Suite", version="1.0.0")


STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")
os.makedirs(STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


async def _read_limited(upload: UploadFile) -> bytes:
    """Read the complete upload; this local single-user app intentionally has no size cap."""
    return await upload.read()


def _download_response(data: bytes, filename: str, media_type: str) -> Response:
    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/")
async def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/api/health")
async def health():
    return {"status": "ok", "engine": "python-local-unlimited"}


@app.post("/api/pdf-info")
async def pdf_info(file: UploadFile = File(...)):
    try:
        data = await _read_limited(file)
        return JSONResponse(pdf_engine.get_pdf_info(data))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/merge")
async def merge(files: List[UploadFile] = File(...)):
    if len(files) < 2:
        raise HTTPException(status_code=400, detail="Please upload at least 2 PDF files.")
    try:
        contents = [await f.read() for f in files]
        result = pdf_engine.merge_pdfs(contents)
        return _download_response(result, "merged.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/split")
async def split(
    file: UploadFile = File(...),
    mode: str = Form("all"),
    ranges: str = Form(""),
    every_n: int = Form(1),
):
    try:
        data = await _read_limited(file)
        out, fname, mtype = pdf_engine.split_pdf(data, mode=mode, ranges=ranges, every_n=every_n)
        return _download_response(out, fname, mtype)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/organize")
async def organize(file: UploadFile = File(...), page_order: str = Form(...)):
    try:
        order = [int(x.strip()) for x in page_order.split(",") if x.strip()]
        if not order:
            raise ValueError("Page order cannot be empty.")
        data = await _read_limited(file)
        result = pdf_engine.organize_pdf(data, order)
        return _download_response(result, "organized.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/compress")
async def compress(file: UploadFile = File(...), level: str = Form("medium")):
    try:
        data = await _read_limited(file)
        result = pdf_engine.compress_pdf(data, level=level)
        return _download_response(result, "compressed.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/rotate")
async def rotate(
    file: UploadFile = File(...),
    angle: int = Form(90),
    pages: str = Form(""),
):
    try:
        data = await _read_limited(file)
        result = pdf_engine.rotate_pdf(data, angle=angle, pages=pages)
        return _download_response(result, "rotated.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/pdf-to-images")
async def pdf_to_images(
    file: UploadFile = File(...),
    fmt: str = Form("jpg"),
    dpi: int = Form(150),
):
    try:
        data = await _read_limited(file)
        out, fname, mtype = pdf_engine.pdf_to_images(data, fmt=fmt, dpi=dpi)
        return _download_response(out, fname, mtype)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/images-to-pdf")
async def images_to_pdf(
    files: List[UploadFile] = File(...),
    page_size: str = Form("fit"),
    orientation: str = Form("portrait"),
):
    try:
        contents = [await f.read() for f in files]
        result = pdf_engine.images_to_pdf(contents, page_size=page_size, orientation=orientation)
        return _download_response(result, "images_converted.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/pdf-to-word")
async def pdf_to_word(file: UploadFile = File(...)):
    try:
        data = await _read_limited(file)
        with tempfile.TemporaryDirectory() as tmp:
            result = pdf_engine.pdf_to_word(data, tmp)
        return _download_response(
            result,
            "converted.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/pdf-to-excel")
async def pdf_to_excel(file: UploadFile = File(...)):
    try:
        data = await _read_limited(file)
        result = pdf_engine.pdf_to_excel(data)
        return _download_response(
            result,
            "extracted.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/pdf-to-text")
async def pdf_to_text(file: UploadFile = File(...), as_html: bool = Form(False)):
    try:
        data = await _read_limited(file)
        out, fname, mtype = pdf_engine.pdf_to_text(data, as_html=as_html)
        return _download_response(out, fname, mtype)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/doc-to-pdf")
async def doc_to_pdf(file: UploadFile = File(...)):
    try:
        data = await _read_limited(file)
        result = pdf_engine.text_or_docx_to_pdf(data, file.filename or "document.txt")
        return _download_response(result, "converted.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/watermark")
async def watermark(
    file: UploadFile = File(...),
    text: str = Form("CONFIDENTIAL"),
    opacity: float = Form(0.25),
    font_size: int = Form(48),
    angle: int = Form(0),
):
    try:
        data = await _read_limited(file)
        result = pdf_engine.watermark_pdf(
            data, text=text, opacity=opacity, font_size=font_size, angle=angle
        )
        return _download_response(result, "watermarked.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/add-text")
async def add_text(
    file: UploadFile = File(...),
    text: str = Form("OVERLAY"),
    x: float = Form(100),
    y: float = Form(100),
    font_size: int = Form(12),
    pages: str = Form(""),
):
    try:
        data = await _read_limited(file)
        result = pdf_engine.add_text_overlay(
            data, text=text, x=x, y=y, font_size=font_size, pages=pages
        )
        return _download_response(result, "text_overlay.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/page-numbers")
async def page_numbers(
    file: UploadFile = File(...),
    position: str = Form("bottom-center"),
    start_num: int = Form(1),
    fmt: str = Form("{n} / {total}"),
):
    try:
        data = await _read_limited(file)
        result = pdf_engine.add_page_numbers(data, position=position, start_num=start_num, fmt=fmt)
        return _download_response(result, "numbered.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/protect")
async def protect(file: UploadFile = File(...), password: str = Form(...)):
    try:
        data = await _read_limited(file)
        result = pdf_engine.protect_pdf(data, password=password)
        return _download_response(result, "protected.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/unlock")
async def unlock(file: UploadFile = File(...), password: str = Form(...)):
    try:
        data = await _read_limited(file)
        result = pdf_engine.unlock_pdf(data, password=password)
        return _download_response(result, "unlocked.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/repair")
async def repair(file: UploadFile = File(...)):
    try:
        data = await _read_limited(file)
        result = pdf_engine.repair_pdf(data)
        return _download_response(result, "repaired.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/extract-images")
async def extract_images(file: UploadFile = File(...)):
    try:
        data = await _read_limited(file)
        result = pdf_engine.extract_images(data)
        return _download_response(result, "extracted_images.zip", "application/zip")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/crop")
async def crop(
    file: UploadFile = File(...),
    top: float = Form(0),
    right: float = Form(0),
    bottom: float = Form(0),
    left: float = Form(0),
):
    try:
        data = await _read_limited(file)
        result = pdf_engine.crop_pdf(data, top=top, right=right, bottom=bottom, left=left)
        return _download_response(result, "cropped.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/ocr")
async def ocr(file: UploadFile = File(...), lang: str = Form("eng")):
    try:
        data = await _read_limited(file)
        out, fname, mtype = pdf_engine.ocr_pdf(data, lang=lang)
        return _download_response(out, fname, mtype)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/sign")
async def sign(
    file: UploadFile = File(...),
    sig_data_url: str = Form(...),
    page_num: int = Form(1),
    pages: str = Form(""),
    x_pct: float = Form(70.0),
    y_pct: float = Form(80.0),
    width_pct: float = Form(20.0),
):
    try:
        data = await _read_limited(file)
        result = pdf_engine.sign_pdf(
            data,
            sig_data_url=sig_data_url,
            page_num=page_num,
            pages=pages,
            x_pct=x_pct,
            y_pct=y_pct,
            width_pct=width_pct,
        )
        return _download_response(result, "signed.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/compare")
async def compare(files: List[UploadFile] = File(...)):
    if len(files) != 2:
        raise HTTPException(status_code=400, detail="Please upload exactly 2 PDF files to compare.")
    try:
        b1 = await _read_limited(files[0])
        b2 = await _read_limited(files[1])
        result = pdf_engine.compare_pdfs(b1, b2)
        return _download_response(result, "comparison_report.html", "text/html")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/redact")
async def redact(file: UploadFile = File(...), terms: str = Form(...)):
    try:
        data = await _read_limited(file)
        result = pdf_engine.redact_pdf(data, terms=terms)
        return _download_response(result, "redacted.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/batch")
async def batch(
    files: List[UploadFile] = File(...),
    action: str = Form("compress"),
    param: str = Form(""),
):
    if not files:
        raise HTTPException(status_code=400, detail="Please upload at least 1 PDF file.")
    try:
        items = [(f.filename or f"file_{i}.pdf", await f.read()) for i, f in enumerate(files)]
        result = pdf_engine.batch_process(items, action=action, param=param)
        return _download_response(result, "batch_output.zip", "application/zip")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
