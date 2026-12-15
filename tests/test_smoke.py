"""Smoke tests: launch the real server (subprocess, isolated DB/storage)
and exercise key endpoints over HTTP. Stdlib only (unittest + urllib).

Run from the project root:
    .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pymupdf as fitz
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
PYTHON = str(VENV_PY) if VENV_PY.exists() else sys.executable


def make_pdf(pages):
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self):
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.tmp = tempfile.mkdtemp(prefix="pdfm_test_")
        env = dict(os.environ)
        # Force the SQLite backend: a non-Postgres DATABASE_URL wins over any
        # local .env (Neon/Supabase) the developer machine may have.
        env["DATABASE_URL"] = "disabled-for-tests"
        env.pop("SUPABASE_URL", None)
        env.pop("SUPABASE_SERVICE_ROLE_KEY", None)
        env["PDFM_DB_PATH"] = os.path.join(self.tmp, "test.db")
        env["PDFM_STORAGE_ROOT"] = os.path.join(self.tmp, "storage")
        # Use production defaults (unlimited concurrency/storage) unless the
        # outer environment overrides them.
        env.pop("PDFM_MAX_CONCURRENT_OPS", None)
        # Deterministic offline RAG in tests (no local LLM / Gemini calls).
        env.pop("PDFM_LLM_BASE_URL", None)
        env.pop("GEMINI_API_KEY", None)
        # Bound any LibreOffice attempt so a broken local LO can't stall the suite.
        env["PDFM_OFFICE_TIMEOUT"] = "30"
        self.proc = subprocess.Popen(
            [PYTHON, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=str(ROOT), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                urllib.request.urlopen(self.base + "/api/health", timeout=5)
                return
            except Exception:
                time.sleep(0.5)
        raise RuntimeError("server did not start")

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def req(self, method, path, fields=None, files=None, token=None):
        headers = {"Authorization": "Bearer " + token} if token else {}
        body = None
        if fields is not None or files:
            boundary = "----py" + uuid.uuid4().hex
            parts = []
            for k, v in (fields or {}).items():
                parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
            for k, v in (files or {}).items():
                for fname, content, ctype in (v if isinstance(v, list) else [v]):
                    parts.append(
                        f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{fname}\"\r\n"
                        f"Content-Type: {ctype}\r\n\r\n".encode() + content + b"\r\n"
                    )
            body = b"".join(parts) + f"--{boundary}--\r\n".encode()
            headers["Content-Type"] = "multipart/form-data; boundary=" + boundary
        request = urllib.request.Request(self.base + path, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=300) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()


class SmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = Server()
        cls.user = "t" + uuid.uuid4().hex[:10]
        cls.pw = "testpass123"
        cls.srv.req("POST", "/api/register", fields={"username": cls.user, "password": cls.pw})
        status, _, body = cls.srv.req("POST", "/api/login", fields={"username": cls.user, "password": cls.pw})
        assert status == 200, body
        cls.tok = json.loads(body)["token"]
        cls.pdf = make_pdf(["Hello page1", "Page2 text"])

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()

    def upload(self, content=None, name="a.pdf"):
        return {"file": [(name, content if content is not None else self.pdf, "application/pdf")]}

    def test_health_readiness(self):
        status, _, body = self.srv.req("GET", "/api/health")
        data = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(data["checks"]["database"])
        self.assertTrue(data["checks"]["storage"])

    def test_unauthorized_rejected(self):
        status, _, _ = self.srv.req("POST", "/api/pdf-info", files=self.upload())
        self.assertEqual(status, 401)

    def _merge(self):
        status, headers, body = self.srv.req(
            "POST", "/api/merge",
            files={"files": [("a.pdf", self.pdf, "application/pdf"), ("b.pdf", self.pdf, "application/pdf")]},
            token=self.tok,
        )
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"%PDF"))
        return headers

    def test_merge_and_pdf_info(self):
        status, _, body = self.srv.req("POST", "/api/pdf-info", files=self.upload(), token=self.tok)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["page_count"], 2)
        self._merge()

    def test_pdf_to_text(self):
        status, _, body = self.srv.req("POST", "/api/pdf-to-text", files=self.upload(), token=self.tok)
        self.assertEqual(status, 200)
        self.assertIn(b"Hello page1", body)

    def test_add_text_endpoint(self):
        status, _, body = self.srv.req(
            "POST", "/api/add-text", files=self.upload(),
            fields={"text": "OVERLAY", "x": "50", "y": "50"}, token=self.tok,
        )
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"%PDF"))

    def test_corrupt_upload_generic_error(self):
        status, _, body = self.srv.req("POST", "/api/pdf-info", files=self.upload(b"not a pdf"), token=self.tok)
        self.assertEqual(status, 400)
        self.assertIn(b"Processing failed", body)

    def test_doc_to_pdf_bengali_and_wrapping(self):
        bn = ("\u0986\u09b8\u09b8\u09be\u09b2\u09be\u09ae\u09c1 "
              "\u0986\u09b2\u09be\u0987\u0995\u09c1\u09ae, "
              "\u098f\u099f\u09bf \u09ac\u09be\u0982\u09b2\u09be \u099f\u09c7\u09b8\u09cd\u099f\u0964")
        long_line = " ".join(["word"] * 60)
        content = (bn + "\n" + long_line).encode("utf-8")
        status, _, body = self.srv.req(
            "POST", "/api/doc-to-pdf",
            files={"file": [("bn.txt", content, "text/plain")]}, token=self.tok,
        )
        self.assertEqual(status, 200)
        doc = fitz.open(stream=body, filetype="pdf")
        text = "".join(page.get_text("text") for page in doc)
        # Extraction spacing differs between the reportlab path (local) and
        # LibreOffice path (CI/Docker); compare whitespace-insensitively.
        self.assertIn("".join(bn.split()), "".join(text.split()))
        self.assertEqual(text.count("word"), 60)

    def test_images_to_pdf_exif_orientation(self):
        img = Image.new("RGB", (200, 100), (180, 40, 40))
        exif = img.getexif()
        exif[274] = 6  # rotate 90 CW for display
        buf = io.BytesIO()
        img.save(buf, format="JPEG", exif=exif.tobytes())
        status, _, body = self.srv.req(
            "POST", "/api/images-to-pdf",
            files={"files": [("photo.jpg", buf.getvalue(), "image/jpeg")]}, token=self.tok,
        )
        self.assertEqual(status, 200)
        doc = fitz.open(stream=body, filetype="pdf")
        rect = doc[0].rect
        self.assertAlmostEqual(rect.width, 100)
        self.assertAlmostEqual(rect.height, 200)

    def test_images_to_pdf_modes_and_garbage(self):
        # LA-mode PNG previously crashed JPEG saving in the engine.
        buf = io.BytesIO()
        Image.new("LA", (120, 80)).save(buf, format="PNG")
        status, _, body = self.srv.req(
            "POST", "/api/images-to-pdf",
            files={"files": [("x.png", buf.getvalue(), "image/png")]}, token=self.tok,
        )
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"%PDF"))
        # Garbage bytes must produce a clear, readable error (not a generic 400).
        status, _, body = self.srv.req(
            "POST", "/api/images-to-pdf",
            files={"files": [("x.jpg", b"not an image", "image/jpeg")]}, token=self.tok,
        )
        self.assertEqual(status, 400)
        self.assertIn(b"could not be read as an image", body)

    def test_images_to_pdf_heic(self):
        try:
            from pillow_heif import register_heif_opener
            register_heif_opener()
            buf = io.BytesIO()
            Image.new("RGB", (200, 100), (30, 120, 200)).save(buf, format="HEIF")
            data = buf.getvalue()
        except Exception as e:  # noqa: BLE001 - pillow_heif optional in test env
            self.skipTest(f"HEIC generation unavailable: {e}")
        status, _, body = self.srv.req(
            "POST", "/api/images-to-pdf",
            files={"files": [("photo.heic", data, "image/heic")]}, token=self.tok,
        )
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"%PDF"))

    def test_docx_table_and_order(self):
        from docx import Document
        doc = Document()
        doc.add_paragraph("FIRST_PARA")
        table = doc.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "CELL_1"
        table.cell(0, 1).text = "CELL_2"
        doc.add_paragraph("LAST_PARA")
        buf = io.BytesIO()
        doc.save(buf)
        status, _, body = self.srv.req(
            "POST", "/api/doc-to-pdf",
            files={"file": [("t.docx", buf.getvalue(),
                             "application/vnd.openxmlformats-officedocument.wordprocessingml.document")]},
            token=self.tok,
        )
        self.assertEqual(status, 200)
        text = fitz.open(stream=body, filetype="pdf")[0].get_text("text")
        self.assertLess(text.find("FIRST_PARA"), text.find("CELL_1"))
        self.assertLess(text.find("CELL_1"), text.find("LAST_PARA"))

    def test_files_list_download_delete(self):
        headers = self._merge()
        disp = headers.get("Content-Disposition", "")
        stored = disp.split('filename="')[1].split('"')[0]
        status, _, body = self.srv.req("GET", "/api/files", token=self.tok)
        self.assertEqual(status, 200)
        names = [f["stored_name"] for f in json.loads(body)["files"]]
        self.assertIn(stored, names)
        status, _, body = self.srv.req("GET", f"/api/download/{stored}", token=self.tok)
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"%PDF"))
        status, _, _ = self.srv.req("DELETE", f"/api/files/{stored}", token=self.tok)
        self.assertEqual(status, 200)
        status, _, body = self.srv.req("GET", f"/api/download/{stored}", token=self.tok)
        self.assertEqual(status, 404)

    def test_bengali_filename_download(self):
        bn_name = "\u09ac\u09be\u0982\u09b2\u09be.pdf"
        status, headers, body = self.srv.req(
            "POST", "/api/merge",
            files={"files": [(bn_name, self.pdf, "application/pdf"), ("b.pdf", self.pdf, "application/pdf")]},
            token=self.tok,
        )
        self.assertEqual(status, 200)
        disp = headers.get("Content-Disposition", "")
        # Merge streams from disk (FileResponse); stored name is ASCII-safe.
        self.assertTrue(disp.startswith("attachment;"))
        stored = disp.split('filename="')[1].split('"')[0]
        status, headers, body = self.srv.req("GET", f"/api/download/{stored}", token=self.tok)
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"%PDF"))
        self.assertIn("filename*=", headers.get("Content-Disposition", ""))

    def test_organize_invalid_pages(self):
        status, _, body = self.srv.req(
            "POST", "/api/organize", files=self.upload(),
            fields={"page_order": "99"}, token=self.tok,
        )
        self.assertEqual(status, 400)
        self.assertIn(b"None of the requested pages", body)

    def test_encrypted_pdf_info_message(self):
        sys.path.insert(0, str(ROOT))
        from app.pdf_engine import protect_pdf
        protected = protect_pdf(self.pdf, "secret123")
        status, _, body = self.srv.req(
            "POST", "/api/pdf-info",
            files={"file": [("locked.pdf", protected, "application/pdf")]}, token=self.tok,
        )
        self.assertEqual(status, 400)
        self.assertIn(b"password-protected", body)

    def test_thumbnails_cap(self):
        # Default PDFM_MAX_THUMBS=200: a 60-page PDF yields all 60 thumbnails.
        many = make_pdf([f"Page {i}" for i in range(60)])
        status, _, body = self.srv.req(
            "POST", "/api/pdf-info",
            files={"file": [("many.pdf", many, "application/pdf")]}, token=self.tok,
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(body)["thumbnails"]), 60)

    def test_empty_password_rejected(self):
        # Empty multipart field -> 422 from the form parser; short -> 400 from our check.
        user = "t" + uuid.uuid4().hex[:10]
        status, _, _ = self.srv.req(
            "POST", "/api/register",
            fields={"username": user, "password": ""},
        )
        self.assertIn(status, (400, 422))
        status, _, _ = self.srv.req(
            "POST", "/api/register",
            fields={"username": user, "password": "abc"},
        )
        self.assertEqual(status, 400)

    def test_change_password_flow(self):
        status, _, _ = self.srv.req(
            "POST", "/api/change-password",
            fields={"current_password": "wrong-current", "new_password": "newpass456"},
            token=self.tok,
        )
        self.assertEqual(status, 400)
        status, _, body = self.srv.req(
            "POST", "/api/change-password",
            fields={"current_password": self.pw, "new_password": "newpass456"},
            token=self.tok,
        )
        self.assertEqual(status, 200)
        tok2 = json.loads(body)["token"]
        # old token invalidated, new token works
        status, _, _ = self.srv.req("POST", "/api/pdf-info", files=self.upload(), token=self.tok)
        self.assertEqual(status, 401)
        status, _, _ = self.srv.req("POST", "/api/pdf-info", files=self.upload(), token=tok2)
        self.assertEqual(status, 200)
        # restore original password + token for the remaining tests
        status, _, body = self.srv.req(
            "POST", "/api/change-password",
            fields={"current_password": "newpass456", "new_password": self.pw},
            token=tok2,
        )
        self.assertEqual(status, 200)
        # NOTE: set on the class — unittest creates a fresh instance per test,
        # so an instance attribute would not carry the new token to later tests.
        type(self).tok = json.loads(body)["token"]

    def test_unlimited_storage_keeps_all_jobs(self):
        # Seed 105 job rows/files directly; a merge triggers fifo_cleanup.
        # With unlimited defaults (0 caps) nothing may be evicted.
        import sqlite3
        db_path = os.path.join(self.srv.tmp, "test.db")
        user_dir = os.path.join(self.srv.tmp, "storage", self.user)
        os.makedirs(user_dir, exist_ok=True)
        conn = sqlite3.connect(db_path)
        for i in range(105):
            name = f"seed_{i:03d}.pdf"
            with open(os.path.join(user_dir, name), "wb") as f:
                f.write(b"%PDF seeded")
            conn.execute(
                "INSERT INTO file_jobs (owner_id,username,original_name,stored_name,file_path,action) VALUES (?,?,?,?,?,?)",
                (0, self.user, name, name, name, "merge"),
            )
        conn.commit()
        conn.close()
        self._merge()
        conn = sqlite3.connect(db_path)
        count = conn.execute(
            "SELECT COUNT(*) FROM file_jobs WHERE username = ?", (self.user,)
        ).fetchone()[0]
        conn.close()
        self.assertGreaterEqual(count, 106)

    def test_orphan_input_copies_purged_at_1000(self):
        user_dir = os.path.join(self.srv.tmp, "storage", self.user)
        os.makedirs(user_dir, exist_ok=True)
        for i in range(1005):
            with open(os.path.join(user_dir, f"orphan_{i:04d}.pdf"), "wb") as f:
                f.write(b"x")
        self._merge()  # triggers fifo_cleanup orphan purge
        remaining = [f for f in os.listdir(user_dir) if f.startswith("orphan_")]
        # Total orphans (seeded + the merge's own 2 input copies) are capped at
        # 1000, newest kept — so seeded files remaining is <= 1000, close to it.
        self.assertLessEqual(len(remaining), 1000)
        self.assertGreater(len(remaining), 900)

    def test_image_resize(self):
        buf = io.BytesIO()
        Image.new("RGB", (400, 200), (10, 20, 30)).save(buf, format="PNG")
        status, _, body = self.srv.req(
            "POST", "/api/image-resize",
            files={"file": [("photo.png", buf.getvalue(), "image/png")]},
            fields={"width": "100", "height": "0", "fmt": "jpg"},
            token=self.tok,
        )
        self.assertEqual(status, 200)
        resized = Image.open(io.BytesIO(body))
        self.assertEqual(resized.size, (100, 50))
        self.assertEqual(resized.format, "JPEG")

    def test_summarize_pdf(self):
        doc = fitz.open()
        page = doc.new_page(width=600, height=400)
        page.insert_textbox(
            fitz.Rect(50, 50, 550, 350),
            "Photosynthesis is the process by which plants convert sunlight into energy. "
            "Chlorophyll in leaves absorbs light mostly in blue and red wavelengths. "
            "The process produces oxygen as a byproduct of splitting water molecules. "
            "Plants use the produced glucose to grow and to store energy for later. "
            "Almost all life on Earth depends directly or indirectly on photosynthesis.",
            fontsize=11,
        )
        pdf = doc.tobytes()
        doc.close()
        status, _, body = self.srv.req(
            "POST", "/api/summarize-pdf",
            files={"file": [("bio.pdf", pdf, "application/pdf")]},
            fields={"max_sentences": "3"}, token=self.tok,
        )
        self.assertEqual(status, 200)
        self.assertIn(b"Photosynthesis", body)
        self.assertIn(b"Summary", body)

    def test_office_pptx_to_pdf(self):
        from pptx import Presentation
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = "My Slide Title"
        slide.placeholders[1].text = "Bullet point one about photosynthesis and plants."
        buf = io.BytesIO()
        prs.save(buf)
        status, _, body = self.srv.req(
            "POST", "/api/office-to-pdf",
            files={"file": [("deck.pptx", buf.getvalue(),
                             "application/vnd.openxmlformats-officedocument.presentationml.presentation")]},
            token=self.tok,
        )
        self.assertEqual(status, 200)
        text = fitz.open(stream=body, filetype="pdf")[0].get_text("text")
        self.assertIn("My Slide Title", text)

    def test_office_docx_to_pdf(self):
        from docx import Document
        doc = Document()
        doc.add_paragraph("Office conversion smoke paragraph")
        buf = io.BytesIO()
        doc.save(buf)
        status, _, body = self.srv.req(
            "POST", "/api/office-to-pdf",
            files={"file": [("sample.docx", buf.getvalue(),
                             "application/vnd.openxmlformats-officedocument.wordprocessingml.document")]},
            token=self.tok,
        )
        if status == 400 and b"LibreOffice" in body:
            self.skipTest("LibreOffice conversion unavailable in this environment")
        self.assertEqual(status, 200)
        text = fitz.open(stream=body, filetype="pdf")[0].get_text("text")
        self.assertIn("Office conversion smoke paragraph", text)

    def _multi_topic_pdf(self):
        topics = [
            "Photosynthesis is how plants make food from sunlight using chlorophyll in leaves. "
            "Plants absorb carbon dioxide from air and release oxygen during photosynthesis. "
            "Glucose produced by photosynthesis stores energy for plant growth and repair.",
            "The national budget allocates tax revenue to healthcare education and roads. "
            "Finance ministers present the budget with taxes subsidies and public spending plans. "
            "Economists debate whether the budget deficit will harm long term growth.",
            "Cricket is played with a bat ball wickets and two teams of eleven players. "
            "A batsman scores runs by hitting the cricket ball towards the boundary. "
            "The cricket world cup tournament happens every four years between nations.",
        ]
        doc = fitz.open()
        for text in topics:
            page = doc.new_page(width=600, height=400)
            page.insert_textbox(fitz.Rect(50, 50, 550, 350), text, fontsize=11)
        data = doc.tobytes()
        doc.close()
        return data

    def test_chat_pdf_offline_retrieval(self):
        pdf = self._multi_topic_pdf()
        status, _, body = self.srv.req(
            "POST", "/api/chat-pdf",
            files={"file": [("topics.pdf", pdf, "application/pdf")]},
            fields={"question": "How do plants make food from sunlight?"},
            token=self.tok,
        )
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertIn("offline", data["mode"])
        self.assertTrue(data["sources"])
        self.assertEqual(data["sources"][0]["page"], 1)
        self.assertIn("photosynthesis", data["answer"].lower())
        status, _, body = self.srv.req(
            "POST", "/api/chat-pdf",
            files={"file": [("topics.pdf", pdf, "application/pdf")]},
            fields={"question": "When is the cricket world cup held?"},
            token=self.tok,
        )
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["sources"][0]["page"], 3)

    def test_chat_pdf_scanned_no_text(self):
        buf = io.BytesIO()
        Image.new("RGB", (200, 50), "white").save(buf, format="PNG")
        doc = fitz.open()
        pg = doc.new_page(width=220, height=70)
        pg.insert_image(fitz.Rect(10, 10, 210, 60), stream=buf.getvalue())
        scan = doc.tobytes()
        doc.close()
        status, _, body = self.srv.req(
            "POST", "/api/chat-pdf",
            files={"file": [("scan.pdf", scan, "application/pdf")]},
            fields={"question": "What does this say?"},
            token=self.tok,
        )
        self.assertEqual(status, 400)
        self.assertIn(b"OCR", body)

    def test_chat_upload_once_then_doc_id_questions(self):
        pdf = self._multi_topic_pdf()
        status, _, body = self.srv.req(
            "POST", "/api/chat-pdf/upload",
            files={"file": [("topics.pdf", pdf, "application/pdf")]},
            token=self.tok,
        )
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["page_count"], 3)
        self.assertGreaterEqual(data["chunk_count"], 3)
        doc_id = data["doc_id"]
        # Questions now need no file upload — just the doc_id.
        for question, expected_page in [
            ("When is the cricket world cup held?", 3),
            ("How do plants make food from sunlight?", 1),
        ]:
            status, _, body = self.srv.req(
                "POST", "/api/chat-pdf",
                fields={"doc_id": doc_id, "question": question},
                token=self.tok,
            )
            self.assertEqual(status, 200)
            answer = json.loads(body)
            self.assertEqual(answer["sources"][0]["page"], expected_page)
        # Unknown doc_id -> 404 (and must not index another user's/none doc)
        status, _, _ = self.srv.req(
            "POST", "/api/chat-pdf",
            fields={"doc_id": "nope_missing.pdf", "question": "anything?"},
            token=self.tok,
        )
        self.assertEqual(status, 404)

    def test_ocr_searchable_pdf(self):
        sys.path.insert(0, str(ROOT))
        from app.pdf_engine import _find_tesseract_cmd
        if not _find_tesseract_cmd():
            self.skipTest("tesseract binary not found")
        src = fitz.open()
        page = src.new_page(width=600, height=200)
        page.insert_text((40, 100), "Hello OCR world", fontsize=36)
        png = page.get_pixmap(matrix=fitz.Matrix(3, 3)).tobytes("png")
        src.close()
        doc = fitz.open()
        pg = doc.new_page(width=600, height=200)
        pg.insert_image(fitz.Rect(0, 0, 600, 200), stream=png)
        scan = doc.tobytes()
        doc.close()
        status, _, body = self.srv.req(
            "POST", "/api/ocr-pdf",
            files={"file": [("scan.pdf", scan, "application/pdf")]},
            fields={"lang": "eng"}, token=self.tok,
        )
        self.assertEqual(status, 200)
        result = fitz.open(stream=body, filetype="pdf")
        normalized = " ".join(result[0].get_text("text").split())
        self.assertIn("Hello OCR world", normalized)
        self.assertGreaterEqual(len(result[0].get_images()), 1)

    def test_docx_image_preserved(self):
        from docx import Document
        img_buf = io.BytesIO()
        Image.new("RGB", (300, 150), (200, 60, 60)).save(img_buf, format="PNG")
        doc = Document()
        doc.add_paragraph("Before image paragraph")
        doc.add_picture(io.BytesIO(img_buf.getvalue()))
        doc.add_paragraph("After image paragraph")
        buf = io.BytesIO()
        doc.save(buf)
        status, _, body = self.srv.req(
            "POST", "/api/doc-to-pdf",
            files={"file": [("pic.docx", buf.getvalue(),
                             "application/vnd.openxmlformats-officedocument.wordprocessingml.document")]},
            token=self.tok,
        )
        self.assertEqual(status, 200)
        result = fitz.open(stream=body, filetype="pdf")
        text = "".join(p.get_text("text") for p in result)
        self.assertIn("Before image paragraph", text)
        self.assertIn("After image paragraph", text)
        self.assertGreaterEqual(sum(len(p.get_images()) for p in result), 1)

    def test_passport_photo(self):
        buf = io.BytesIO()
        Image.new("RGB", (1200, 900), (180, 160, 140)).save(buf, format="JPEG")
        status, _, body = self.srv.req(
            "POST", "/api/passport-photo",
            files={"file": [("photo.jpg", buf.getvalue(), "image/jpeg")]},
            fields={"copies": "8", "out_type": "sheet-pdf"}, token=self.tok,
        )
        self.assertEqual(status, 200)
        doc = fitz.open(stream=body, filetype="pdf")
        self.assertEqual(len(doc[0].get_images()), 8)
        status, _, body = self.srv.req(
            "POST", "/api/passport-photo",
            files={"file": [("photo.jpg", buf.getvalue(), "image/jpeg")]},
            fields={"out_type": "single-jpg"}, token=self.tok,
        )
        self.assertEqual(status, 200)
        self.assertEqual(Image.open(io.BytesIO(body)).size, (413, 532))

    def test_remove_background(self):
        try:
            import rembg  # noqa: F401
        except Exception:
            self.skipTest("rembg not installed in this environment")
        img = Image.new("RGB", (300, 300), (255, 255, 255))
        from PIL import ImageDraw
        ImageDraw.Draw(img).ellipse([75, 75, 225, 225], fill=(200, 40, 40))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        status, _, body = self.srv.req(
            "POST", "/api/remove-bg",
            files={"file": [("obj.png", buf.getvalue(), "image/png")]},
            token=self.tok,
        )
        if status == 400:
            self.skipTest(f"rembg unavailable at runtime: {body[:200]!r}")
        self.assertEqual(status, 200)
        out_img = Image.open(io.BytesIO(body))
        self.assertEqual(out_img.mode, "RGBA")
        self.assertLess(out_img.getpixel((0, 0))[3], 10)  # corner transparent

    def test_fill_form(self):
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((50, 50), "Name form")
        w1 = fitz.Widget()
        w1.field_name = "name"
        w1.field_type = fitz.PDF_WIDGET_TYPE_TEXT
        w1.rect = fitz.Rect(50, 70, 300, 95)
        w1.field_value = ""
        page.add_widget(w1)
        form_pdf = doc.tobytes()
        doc.close()
        status, _, body = self.srv.req(
            "POST", "/api/form-fields",
            files={"file": [("form.pdf", form_pdf, "application/pdf")]}, token=self.tok,
        )
        self.assertEqual(status, 200)
        self.assertIn("name", [f["name"] for f in json.loads(body)["fields"]])
        status, _, body = self.srv.req(
            "POST", "/api/fill-form",
            files={"file": [("form.pdf", form_pdf, "application/pdf")]},
            fields={"values": json.dumps({"name": "Rahim Uddin"})}, token=self.tok,
        )
        self.assertEqual(status, 200)
        result = fitz.open(stream=body, filetype="pdf")
        vals = {w.field_name: w.field_value for pg in result for w in pg.widgets()}
        self.assertEqual(vals.get("name"), "Rahim Uddin")

    def test_chat_multi_doc(self):
        status, _, body = self.srv.req(
            "POST", "/api/chat-pdf/upload",
            files={"file": [("topics.pdf", self._multi_topic_pdf(), "application/pdf")]},
            token=self.tok,
        )
        self.assertEqual(status, 200)
        doc1 = json.loads(body)["doc_id"]
        astro = make_pdf([
            "Quantum telescopes observe distant galaxies and measure redshift of ancient light. "
            "Astrophysicists model star formation inside nebulae using spectroscopy data."
        ])
        status, _, body = self.srv.req(
            "POST", "/api/chat-pdf/upload",
            files={"file": [("astro.pdf", astro, "application/pdf")]},
            token=self.tok,
        )
        self.assertEqual(status, 200)
        doc2 = json.loads(body)["doc_id"]
        status, _, body = self.srv.req(
            "POST", "/api/chat-pdf",
            fields={"doc_id": f"{doc1},{doc2}", "question": "What do telescopes observe in galaxies?"},
            token=self.tok,
        )
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["sources"])
        self.assertEqual(data["sources"][0].get("doc"), "astro.pdf")

    def test_login_throttling(self):
        user = "thr" + uuid.uuid4().hex[:10]
        self.srv.req("POST", "/api/register", fields={"username": user, "password": "testpass123"})
        codes = []
        for _ in range(6):
            status, _, _ = self.srv.req(
                "POST", "/api/login", fields={"username": user, "password": "wrong-password"}
            )
            codes.append(status)
        self.assertEqual(codes[:5], [400] * 5)
        self.assertEqual(codes[5], 429)

    def test_admin_flow(self):
        # First registered user on a fresh DB (setUpClass user) is admin.
        status, _, body = self.srv.req("GET", "/api/admin/users", token=self.tok)
        self.assertEqual(status, 200)
        users = {u["username"]: u for u in json.loads(body)["users"]}
        self.assertTrue(users[self.user]["is_admin"])
        victim = "vic" + uuid.uuid4().hex[:10]
        self.srv.req("POST", "/api/register", fields={"username": victim, "password": "testpass123"})
        status, _, body = self.srv.req("POST", "/api/login", fields={"username": victim, "password": "testpass123"})
        vtok = json.loads(body)["token"]
        status, _, _ = self.srv.req("GET", "/api/admin/users", token=vtok)
        self.assertEqual(status, 403)
        # Admin disables -> victim can no longer log in; enable -> can again.
        status, _, _ = self.srv.req("POST", f"/api/admin/users/{victim}/disable", token=self.tok)
        self.assertEqual(status, 200)
        status, _, _ = self.srv.req("POST", "/api/login", fields={"username": victim, "password": "testpass123"})
        self.assertEqual(status, 400)
        status, _, _ = self.srv.req("POST", f"/api/admin/users/{victim}/enable", token=self.tok)
        self.assertEqual(status, 200)
        # Admin resets victim password -> old fails, new works.
        status, _, _ = self.srv.req(
            "POST", f"/api/admin/users/{victim}/reset-password",
            fields={"new_password": "resetpass1"}, token=self.tok,
        )
        self.assertEqual(status, 200)
        status, _, _ = self.srv.req("POST", "/api/login", fields={"username": victim, "password": "testpass123"})
        self.assertEqual(status, 400)
        status, _, _ = self.srv.req("POST", "/api/login", fields={"username": victim, "password": "resetpass1"})
        self.assertEqual(status, 200)

    def test_chat_session_flow(self):
        status, _, body = self.srv.req(
            "POST", "/api/chat-pdf/upload",
            files={"file": [("topics.pdf", self._multi_topic_pdf(), "application/pdf")]},
            token=self.tok,
        )
        self.assertEqual(status, 200)
        doc_id = json.loads(body)["doc_id"]
        status, _, body = self.srv.req(
            "POST", "/api/chat/sessions",
            fields={"doc_ids": doc_id, "title": "Plant questions"}, token=self.tok,
        )
        self.assertEqual(status, 200)
        session_id = json.loads(body)["session_id"]
        status, _, body = self.srv.req(
            "POST", f"/api/chat/sessions/{session_id}/messages",
            fields={"question": "How do plants make food from sunlight?"}, token=self.tok,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["sources"][0]["page"], 1)
        status, _, body = self.srv.req("GET", f"/api/chat/sessions/{session_id}", token=self.tok)
        self.assertEqual(status, 200)
        messages = json.loads(body)["messages"]
        self.assertEqual([m["role"] for m in messages], ["user", "assistant"])
        # Another user cannot access this session.
        other = "oth" + uuid.uuid4().hex[:10]
        self.srv.req("POST", "/api/register", fields={"username": other, "password": "testpass123"})
        status, _, body = self.srv.req("POST", "/api/login", fields={"username": other, "password": "testpass123"})
        otok = json.loads(body)["token"]
        status, _, _ = self.srv.req("GET", f"/api/chat/sessions/{session_id}", token=otok)
        self.assertEqual(status, 404)

    def test_chat_stream(self):
        status, _, body = self.srv.req(
            "POST", "/api/chat-pdf/upload",
            files={"file": [("topics.pdf", self._multi_topic_pdf(), "application/pdf")]},
            token=self.tok,
        )
        doc_id = json.loads(body)["doc_id"]
        status, headers, body = self.srv.req(
            "POST", "/api/chat-pdf/stream",
            fields={"doc_id": doc_id, "question": "How do plants make food from sunlight?"},
            token=self.tok,
        )
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", headers.get("Content-Type", ""))
        self.assertIn(b'"type": "sources"', body)
        self.assertIn(b'"type": "token"', body)
        self.assertIn(b'"type": "done"', body)
        self.assertIn(b"Photosynthesis", body)

    def test_sign_cert(self):
        try:
            import pyhanko  # noqa: F401
            from cryptography import x509
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import rsa
            from cryptography.hazmat.primitives.serialization import BestAvailableEncryption, pkcs12
            from cryptography.x509.oid import NameOID
            import datetime as _dt
        except Exception:
            self.skipTest("pyhanko/cryptography unavailable")
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Signer")])
        now = _dt.datetime.now(_dt.timezone.utc)
        cert = (
            x509.CertificateBuilder().subject_name(subject).issuer_name(issuer)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - _dt.timedelta(days=1))
            .not_valid_after(now + _dt.timedelta(days=365))
            .sign(key, hashes.SHA256())
        )
        p12 = pkcs12.serialize_key_and_certificates(
            b"test-signer", key, cert, None, BestAvailableEncryption(b"test123")
        )
        files = {
            "file": [("doc.pdf", self.pdf, "application/pdf")],
            "cert_file": [("signer.p12", p12, "application/octet-stream")],
        }
        status, _, body = self.srv.req(
            "POST", "/api/sign-cert", files=files,
            fields={"cert_password": "test123", "reason": "Approval"}, token=self.tok,
        )
        self.assertEqual(status, 200)
        self.assertIn(b"Signature1", body)
        status, _, body = self.srv.req(
            "POST", "/api/sign-cert", files=files,
            fields={"cert_password": "wrong-password"}, token=self.tok,
        )
        self.assertEqual(status, 400)
        self.assertIn(b"Could not load the certificate", body)

    def test_streaming_endpoints(self):
        # Rewired disk-streaming endpoints (merge/compress/pdf-to-images).
        status, _, body = self.srv.req(
            "POST", "/api/compress", files=self.upload(),
            fields={"level": "medium"}, token=self.tok,
        )
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"%PDF"))
        status, _, body = self.srv.req(
            "POST", "/api/pdf-to-images", files=self.upload(),
            fields={"fmt": "jpg", "dpi": "72"}, token=self.tok,
        )
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"PK"))  # 2 pages -> ZIP

    def test_llm_stream_parsers_mocked(self):
        # Unit-level: SSE parsing for local LLM + Gemini (no network/key needed).
        sys.path.insert(0, str(ROOT))
        import app.pdf_engine as eng
        from unittest.mock import MagicMock, patch

        def fake_resp(lines):
            mock = MagicMock()
            mock.__enter__.return_value.__iter__.return_value = iter(lines)
            mock.__exit__.return_value = False
            return mock

        local_lines = [
            b'data: {"choices":[{"delta":{"content":"Hello "}}]}\n',
            b'data: {"choices":[{"delta":{"content":"world"}}]}\n',
            b"data: [DONE]\n\n",
        ]
        with patch.dict(os.environ, {"PDFM_LLM_BASE_URL": "http://localhost:11434/v1"}):
            with patch("app.pdf_engine.urllib.request.urlopen", return_value=fake_resp(local_lines)):
                pieces = list(eng._stream_local_llm("prompt"))
        self.assertEqual(pieces, ["Hello ", "world"])

        gemini_lines = [
            b'data: {"candidates":[{"content":{"parts":[{"text":"Gemini "}]}}]}\n',
            b'data: {"candidates":[{"content":{"parts":[{"text":"stream"}]}}]}\n',
        ]
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch("app.pdf_engine.urllib.request.urlopen", return_value=fake_resp(gemini_lines)):
                pieces = list(eng._stream_gemini("prompt"))
        self.assertEqual(pieces, ["Gemini ", "stream"])

    def test_ocr_scanned_page(self):
        sys.path.insert(0, str(ROOT))
        from app.pdf_engine import _find_tesseract_cmd
        if not _find_tesseract_cmd():
            self.skipTest("tesseract binary not found")
        src = fitz.open()
        page = src.new_page(width=600, height=200)
        page.insert_text((40, 100), "Hello OCR world", fontsize=36)
        png = page.get_pixmap(matrix=fitz.Matrix(3, 3)).tobytes("png")
        src.close()
        doc = fitz.open()
        pg = doc.new_page(width=600, height=200)
        pg.insert_image(fitz.Rect(0, 0, 600, 200), stream=png)
        scan = doc.tobytes()
        doc.close()
        status, _, body = self.srv.req(
            "POST", "/api/ocr",
            files={"file": [("scan.pdf", scan, "application/pdf")]},
            fields={"lang": "eng"}, token=self.tok,
        )
        self.assertEqual(status, 200)
        self.assertIn(b"Hello OCR world", body)


class PgCursorIterationTests(unittest.TestCase):
    """_PgCursor must be iterable like sqlite3 cursors (Neon/Postgres path).

    Regression: fifo_cleanup iterates SELECT results directly; on Postgres
    that raised TypeError: '_PgCursor' object is not iterable.
    """

    def test_cursor_iteration(self):
        sys.path.insert(0, str(ROOT))
        from app.database import _PgCursor

        class FakeCur:
            def __init__(self, rows):
                self._rows = iter(rows)

            def __iter__(self):
                return self._rows

        cur = _PgCursor(FakeCur([{"stored_name": "a.pdf"}, {"stored_name": "b.pdf"}]))
        self.assertEqual({r["stored_name"] for r in cur}, {"a.pdf", "b.pdf"})


if __name__ == "__main__":
    unittest.main()
