import spaces  # MUST come before torch/any CUDA-touching import (ZeroGPU)

import io
import os
import tempfile

import gradio as gr

from pdf_engine import (
    answer_pdf_question,
    compress_pdf,
    get_pdf_form_fields,
    make_passport_photo,
    merge_pdfs_path,
    ocr_pdf,
    ocr_pdf_to_searchable_pdf,
    office_to_pdf,
    pdf_to_images_path,
    resize_image,
    split_pdf,
    summarize_pdf,
)


def _path_of(file):
    """Gradio file inputs may arrive as a path string or a {"path": ...} dict."""
    return file["path"] if isinstance(file, dict) else file


def _read(path):
    with open(_path_of(path), "rb") as f:
        return f.read()


def _write_temp(data: bytes, suffix: str) -> str:
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return path


def _err(fn):
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except gr.Error:
            raise
        except Exception as exc:
            raise gr.Error(str(exc)) from exc

    return wrapper


@spaces.GPU(duration=10)
def _warmup_gpu() -> str:
    """No-op GPU warmup (ZeroGPU requires at least one @spaces.GPU function;
    the real tools below are CPU-bound and never request the GPU)."""
    return "GPU warmup ok (tools below run on CPU)"


@_err
def do_merge(files):
    if not files or len(files) < 2:
        raise gr.Error("Please select at least 2 PDF files.")
    paths = [_path_of(f) for f in files]
    fd, merged_path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    merge_pdfs_path(paths, merged_path)
    return merged_path


@_err
def do_compress(file, level):
    if not file:
        raise gr.Error("Please upload a PDF.")
    out = compress_pdf(_read(file), level=level)
    return _write_temp(out, ".pdf")


@_err
def do_split(file, mode, ranges):
    if not file:
        raise gr.Error("Please upload a PDF.")
    out, fname, _mt = split_pdf(_read(file), mode=mode, ranges=ranges, every_n=1)
    return _write_temp(out, "." + fname.rsplit(".", 1)[-1])


@_err
def do_pdf_to_images(file, fmt, dpi):
    if not file:
        raise gr.Error("Please upload a PDF.")
    produced_path, _fname, _mt = pdf_to_images_path(
        _path_of(file), tempfile.mktemp(), fmt=fmt, dpi=int(dpi)
    )
    return produced_path


@_err
def do_ocr_text(file, lang):
    if not file:
        raise gr.Error("Please upload a PDF.")
    out, _fname, _mt = ocr_pdf(_read(file), lang=lang)
    return out.decode("utf-8", errors="replace")


@_err
def do_ocr_searchable(file, lang):
    if not file:
        raise gr.Error("Please upload a PDF.")
    out = ocr_pdf_to_searchable_pdf(_read(file), lang=lang)
    return _write_temp(out, ".pdf")


@_err
def do_summarize(file, max_sentences):
    if not file:
        raise gr.Error("Please upload a PDF.")
    out, _fname, _mt = summarize_pdf(_read(file), max_sentences=int(max_sentences))
    return out.decode("utf-8", errors="replace")


@_err
def do_chat(file, question):
    if not file:
        raise gr.Error("Please upload a PDF.")
    if not question or not question.strip():
        raise gr.Error("Please enter a question.")
    result = answer_pdf_question(_read(file), question.strip())
    src = ", ".join(f"p.{s['page']}" for s in result["sources"]) or "—"
    return f"{result['answer']}\n\nSources: {src}\nMode: {result['mode']}"


@_err
def do_office_to_pdf(file):
    if not file:
        raise gr.Error("Please upload a PPTX/DOCX/XLSX file.")
    name = os.path.basename(_path_of(file))
    out = office_to_pdf(_read(file), name)
    return _write_temp(out, ".pdf")


@_err
def do_resize(file, width, height, fmt, quality):
    if not file:
        raise gr.Error("Please upload an image.")
    out, _fname, _mt = resize_image(
        _read(file), width=int(width or 0), height=int(height or 0),
        fmt=fmt, quality=int(quality or 85),
    )
    suffix = "." + _fname.rsplit(".", 1)[-1]
    return _write_temp(out, suffix)


@_err
def do_passport(file, copies, out_type):
    if not file:
        raise gr.Error("Please upload a portrait photo.")
    out, fname, _mt = make_passport_photo(
        _read(file), copies=int(copies or 8), out_type=out_type
    )
    return _write_temp(out, "." + fname.rsplit(".", 1)[-1])


@_err
def do_form_fields(file):
    if not file:
        raise gr.Error("Please upload a PDF form.")
    fields = get_pdf_form_fields(_read(file))["fields"]
    if not fields:
        return "No AcroForm fields found in this PDF."
    lines = []
    for f in fields:
        extra = f" options={f['options']}" if f.get("options") else ""
        lines.append(f"{f['name']} ({f['type']}){extra}")
    return "\n".join(lines)


demo = gr.Blocks(title="PDF Manipulator")
with demo:
    gr.Markdown(
        "# 📄 PDF Manipulator — free toolkit\n"
        "Merge, split, compress, OCR (EN/BN), searchable OCR, summarize & chat "
        "with your PDF, Office→PDF, image resize, passport photos.\n"
        "Unofficial demo Space built from the full app "
        "(github.com/mohammadfarhanhossain/pdf_manipulation)."
    )
    gr.Button("🔥 GPU warmup (optional)", size="sm").click(_warmup_gpu, outputs=gr.Textbox(label="GPU"))

    with gr.Tab("Merge"):
        f = gr.File(label="PDFs", file_count="multiple", file_types=[".pdf"])
        out = gr.File(label="Merged PDF")
        gr.Button("Merge").click(do_merge, [f], out)
    with gr.Tab("Compress"):
        f = gr.File(label="PDF", file_types=[".pdf"])
        level = gr.Dropdown(["low", "medium", "extreme"], value="medium", label="Level")
        out = gr.File(label="Compressed PDF")
        gr.Button("Compress").click(do_compress, [f, level], out)
    with gr.Tab("Split"):
        f = gr.File(label="PDF", file_types=[".pdf"])
        mode = gr.Dropdown(["all", "ranges"], value="all", label="Mode")
        ranges = gr.Textbox(label="Ranges (for ranges mode)", placeholder="1-3, 5")
        out = gr.File(label="Output (PDF or ZIP)")
        gr.Button("Split").click(do_split, [f, mode, ranges], out)
    with gr.Tab("PDF → Images"):
        f = gr.File(label="PDF", file_types=[".pdf"])
        fmt = gr.Dropdown(["jpg", "png"], value="jpg", label="Format")
        dpi = gr.Number(value=150, label="DPI", precision=0)
        out = gr.File(label="Image / ZIP")
        gr.Button("Convert").click(do_pdf_to_images, [f, fmt, dpi], out)
    with gr.Tab("OCR Text"):
        f = gr.File(label="Scanned PDF", file_types=[".pdf"])
        lang = gr.Dropdown(["eng", "ben", "eng+ben"], value="eng", label="Language")
        out = gr.Textbox(label="Extracted text", lines=12)
        gr.Button("OCR").click(do_ocr_text, [f, lang], out)
    with gr.Tab("Searchable OCR PDF"):
        f = gr.File(label="Scanned PDF", file_types=[".pdf"])
        lang = gr.Dropdown(["eng", "ben", "eng+ben"], value="eng", label="Language")
        out = gr.File(label="Searchable PDF")
        gr.Button("Make searchable").click(do_ocr_searchable, [f, lang], out)
    with gr.Tab("✨ Summarize"):
        f = gr.File(label="PDF", file_types=[".pdf"])
        n = gr.Number(value=5, label="Sentences", precision=0)
        out = gr.Textbox(label="Summary", lines=12)
        gr.Button("Summarize").click(do_summarize, [f, n], out)
    with gr.Tab("💬 Chat with PDF"):
        f = gr.File(label="PDF", file_types=[".pdf"])
        q = gr.Textbox(label="Question", placeholder="Ask something about this document…")
        out = gr.Textbox(label="Answer", lines=10)
        gr.Button("Ask").click(do_chat, [f, q], out)
    with gr.Tab("📽️ Office → PDF"):
        f = gr.File(label="PPTX / DOCX / XLSX", file_types=[".pptx", ".docx", ".xlsx", ".odp", ".ods", ".odt"])
        out = gr.File(label="PDF")
        gr.Button("Convert to PDF").click(do_office_to_pdf, f, out)
    with gr.Tab("🖼️ Image Resize"):
        f = gr.Image(label="Image", type="filepath")
        w = gr.Number(value=800, label="Width px (0=auto)", precision=0)
        h = gr.Number(value=0, label="Height px (0=auto)", precision=0)
        fmt = gr.Dropdown(["jpg", "png", "webp"], value="jpg", label="Format")
        quality = gr.Number(value=85, label="Quality", precision=0)
        out = gr.Image(label="Resized")
        gr.Button("Resize").click(do_resize, [f, w, h, fmt, quality], out)
    with gr.Tab("🪪 Passport Photo"):
        f = gr.Image(label="Portrait photo", type="filepath")
        copies = gr.Number(value=8, label="Copies on sheet", precision=0)
        out_type = gr.Dropdown(["sheet-pdf", "single-jpg"], value="sheet-pdf", label="Output")
        out = gr.File(label="Output")
        gr.Button("Make passport photo").click(do_passport, [f, copies, out_type], out)
    with gr.Tab("📋 Form Fields"):
        f = gr.File(label="PDF form", file_types=[".pdf"])
        out = gr.Textbox(label="Fields", lines=8)
        gr.Button("List fields").click(do_form_fields, f, out)

if __name__ == "__main__":
    demo.launch(mcp_server=True)
