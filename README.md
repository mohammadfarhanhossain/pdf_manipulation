# PDF Manipulator — Multi-User (local/LAN)

FastAPI + PyMuPDF app with a single-page frontend (`static/index.html`).
All processing is local; files are stored per-user on disk.
**Bind to localhost/LAN only — do not expose to the public internet
without TLS/reverse-proxy hardening.** No upload-size, storage, or
concurrency limits by default (see Configuration to re-enable any).

## Run

```powershell
cd "C:\Automation_project\pdf manipulation"
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open http://127.0.0.1:8000 , register an account (password min. 6 characters;
changeable via `POST /api/change-password`), and use the tools.
Page previews show thumbnails for the first 200 pages by default
(`PDFM_MAX_THUMBS=0` = all pages).
Multi-worker also works (sessions are DB-backed):
`uvicorn app.main:app --workers 2`.

### HTTPS (recommended for login)

```powershell
.venv\Scripts\python gen_cert.py   # writes certs/cert.pem + certs/key.pem (gitignored)
.venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 8443 `
  --ssl-keyfile certs/key.pem --ssl-certfile certs/cert.pem
```

Then open https://127.0.0.1:8443 or https://<LAN-IP>:8443 and log in
there. The cert is self-signed for localhost + this machine's LAN IP, so
browsers show a one-time warning — accept it. CORS allows http/https
from localhost and private LAN addresses (plus `PDFM_EXTRA_ORIGINS`).

## Deploy (Docker / VPS)

```bash
docker compose up -d --build
# app on http://localhost:8000 — data persists in ./data (DB + storage)
```

The image includes Tesseract (eng+ben) and LibreOffice
(Office→PDF). For a public domain, put a reverse proxy with automatic
HTTPS (e.g. Caddy) in front and set `PDFM_EXTRA_ORIGINS` to your domain.
Do not expose the raw app port beyond your own network/VPN without TLS.

**No managed DB needed:** a single Docker container with a `/data`
volume (SQLite + local files) is enough — Neon/Postgres only becomes
necessary for multi-instance deployments.

**Cloud backends (optional, env-driven):**
- **Postgres (Neon or Supabase DB):** set `DATABASE_URL=postgresql://…`
  (Neon: use its pooled or direct connection string; Supabase: project
  connection string). Tables are auto-created on startup (incl.
  `chat_sessions`/`chat_messages`). Without it, local SQLite is used.
- **Supabase Storage sync:** set `SUPABASE_URL=https://<project>.supabase.co`
  and `SUPABASE_SERVICE_ROLE_KEY=…`. Every stored file is then also
  persisted to the `pdfmanipulator` bucket (auto-created, private) under
  `<username>/<stored_name>`, so files survive container restarts on
  ephemeral hosts. Local disk remains the working copy for processing;
  downloads and chat documents are fetched back from the bucket on demand.
  Bucket/object operations are best-effort (failures are logged, requests
  still succeed from the local copy).

Deploy options from this repo:
1. **Render (one-click):** render.com → New → Blueprint → select this
   repo → Apply. Uses `render.yaml` (Docker + persistent `/data` disk).
   Free plan RAM (512 MB) is tight for LibreOffice — scale up for real use.
2. **VPS + GitHub Actions:** add repo secrets `VPS_HOST`, `VPS_USER`,
   `VPS_SSH_KEY` (Settings → Secrets → Actions), then run the
   "Deploy to VPS" workflow (Actions tab → Run workflow). The server
   needs Docker + compose plugin; app serves on port 8000.
3. **Any VPS manually:** `git clone` this repo, `docker compose up -d --build`.

**No-card free options (5–10 users):**
- **Hugging Face Spaces (recommended, genuinely free, no card):** create
  an account, New Space → Docker SDK, then push this repo's files to the
  Space repo (`git remote add hf https://huggingface.co/spaces/<you>/pdf-manipulator`,
  `git push hf main`) with `HUGGINGFACE.md` copied in as the Space
  `README.md` (it carries the required frontmatter). Free Spaces get
  generous RAM, sleep after inactivity and wake on visit; storage is
  ephemeral, so accounts/files reset on restart — fine for a demo/profile.
- **Render free:** use `render.yaml` (now set to the free plan). No card
  needed. Set `DATABASE_URL` (Neon/Postgres connection string) in the
  Render dashboard env settings so accounts/jobs/chat sessions persist;
  uploaded files still live on the ephemeral disk (reset on
  restart/redeploy) unless Supabase Storage sync is also configured
  (see *Cloud backends* above). 512 MB RAM is tight for LibreOffice —
  demo-grade only, fine for 5–10 users.
- **Vercel (services mode):** root `vercel.json` defines a single public
  `fastapi` service (`app`, entrypoint `app/main.py`) with a catch-all
  rewrite — no internal services or bindings (the main app and the
  `hf_space/` Gradio demo never call each other; the demo stays on
  Hugging Face Spaces). Serverless limits apply: no
  LibreOffice/Tesseract subprocess tools, tight bundle/timeout/memory
  budgets, ephemeral filesystem — a degraded demo only. The full app
  belongs on Render (above), a VPS, or locally via Docker.

**Instant public demo (no card, laptop on): Serveo tunnel.**
Serveo gives a public HTTPS URL over plain SSH — no account or card:

```powershell
.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
ssh -R 80:localhost:8000 serveo.net   # prints https://<random>.serveousercontent.com
```

Free-tier visitors see a one-time warning page (click through; Pro removes it).
The link lives only while both processes run on this machine — for an
always-on link use the Render/VPS options above.

**Zero-budget option (5–10 users, always-on): Oracle Cloud Always Free VM.**
(Note: Oracle requires card verification at signup even though the VM
itself is free — skip this path if you can't/won't do that.)
Create a free account (card required for verification, no charge for the
Always Free shapes), launch an Ubuntu VM (ARM A1 or the AMD micro shape;
free-tier specs/capacity vary by region), then on the VM:

```bash
curl -fsSL https://get.docker.com | sh
git clone https://github.com/mohammadfarhanhossain/pdf_manipulation.git app
cd app && docker compose up -d --build
# add swap (helps with LibreOffice/OCR spikes on small RAM):
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
```

Open port 8000 in the cloud security list + OS firewall. The compose
defaults cap heavy concurrency at 2 and container memory at 1800M, which
is the right safe default for a 1–2 GB instance with a handful of users.
Render's free plan is the no-VPS alternative, but its filesystem is
ephemeral without a paid disk (accounts/files reset on restart) and
512 MB RAM will struggle with LibreOffice — fine for a short demo only.

New tools: **Resize/Convert Image**, **Passport Photo** (35×45 mm,
face-aware crop, 4×6 print sheet), **PowerPoint/Office→PDF**
(PPTX/XLSX/DOCX via LibreOffice; basic PPTX layout fallback without it),
**Fill PDF Form** (AcroForm JSON values; list fields with
`POST /api/form-fields`), **✨ AI Summarize PDF** (LLM if configured,
else offline extractive), **✨ Remove Image Background** (`rembg`;
model downloads ~170 MB on first use), and **💬 Chat with PDF (AI RAG)**
(below — now multi-document + optional semantic embeddings).

## Chat with PDF — RAG architecture

`POST /api/chat-pdf` (UI: ✨ AI Tools → Chat with PDF):

1. **Chunk** the PDF's text per page (180-word chunks, 40-word overlap).
2. **Retrieve** the top-5 relevant chunks locally with TF-IDF cosine
   similarity (stdlib only, works offline, EN/BN). If an embeddings
   endpoint is configured (`PDFM_EMBED_BASE_URL` or the local-LLM base
   URL — e.g. Ollama `nomic-embed-text` via `/api/embed`), chunk
   embeddings are stored in the index and retrieval becomes **hybrid**
   (½ TF-IDF + ½ dense cosine), which also matches paraphrase/synonym
   questions that share no keywords with the document. Chat accepts
   **multiple documents** at once (upload several PDFs; answers cite
   `document p.N`).
3. **Generate** the answer from those passages only, with `[p.N]` citations:
   - **Local LLM (preferred, private):** set
     `PDFM_LLM_BASE_URL=http://localhost:11434/v1` (Ollama) and
     `PDFM_LLM_MODEL=qwen3:4b` (any OpenAI-compatible endpoint works).
   - **Gemini API:** set `GEMINI_API_KEY` (and optionally
     `PDFM_GEMINI_MODEL`, default `gemini-2.0-flash`).
   - **Offline fallback:** if neither is configured (or the call fails),
     the answer is the top retrieved passages verbatim — mode is reported
     in the response and in the UI. Follow-up context (`history`) is used
     by LLM modes; offline retrieval uses the current question only.

**Upload-once flow (for large PDFs):** the chat UI first calls
`POST /api/chat-pdf/upload` — the file is streamed to disk (never fully
loaded in RAM), opened by path (mmap), chunked, and its TF-IDF index is
saved next to the stored PDF (`<stored>.index.json`) plus an in-memory
LRU cache (`PDFM_CHAT_CACHE_DOCS`, default 10). Every following question
sends only `{doc_id, question}` — no re-upload, no re-indexing, and it
works even if the server restarted (index reloads from disk; missing
index files are rebuilt automatically from the stored PDF). The stateless
`POST /api/chat-pdf` with a fresh file upload still works too.
Measured on a 53 MB / 100-page file: upload+index peak RAM +49 MB
(disk-spool + path) vs +91 MB for the old bytes/re-index-every-time mode.
Answers are in the question's language.
Set `PDFM_LLM_TIMEOUT` (seconds, default 120) for slow local models.

## Optional: real OCR (scanned pages)

OCR needs the `tesseract` binary in addition to `pytesseract`:

```powershell
winget install --id UB-Mannheim.TesseractOCR --exact `
  --accept-package-agreements --accept-source-agreements
```

English works out of the box after install. For Bengali (`ben` /
`eng+ben` in the OCR tool), copy `ben.traineddata` (from
https://github.com/tesseract-ocr/tessdata) plus `eng.traineddata` and
`osd.traineddata` into `%LOCALAPPDATA%\Tesseract-OCR\tessdata\` and set
the User env var `TESSDATA_PREFIX` to that `tessdata` directory
(it must point **at** the `tessdata` folder, not its parent).
Restart the terminal/server afterwards. Without the binary, OCR still
returns embedded text and notes where OCR was unavailable.

## Chat sessions, streaming, admin, signing

- **Streaming chat:** `POST /api/chat-pdf/stream` (SSE: `sources` → `mode`
  → `token`* → `done`), used by the chat UI. Local LLM and Gemini both
  stream token-by-token; offline mode streams the extractive answer.
- **Chat sessions:** conversations persist in the DB
  (`POST/GET /api/chat/sessions`, `GET/DELETE /api/chat/sessions/{id}`,
  `POST /api/chat/sessions/{id}/messages`). The UI has a session picker;
  history is loaded from the DB server-side for follow-ups.
- **Admin dashboard** (first registered account is admin): stats, user
  list with storage/file counts, disable/enable accounts, delete users,
  and admin password reset (`POST /api/admin/users/{username}/reset-password`).
  Login throttling: 5 failures / 10 min per username → HTTP 429.
- **Digital signing:** `POST /api/sign-cert` cryptographically signs with
  a PKCS#12 certificate via pyHanko (cert bytes are never stored).
  Verified signatures validate as intact/trusted with the signer cert.
- **CI:** `.github/workflows/ci.yml` runs the smoke suite (with
  LibreOffice+Tesseract installed, so the DOCX test runs there) and a
  Docker build check on every push/PR.

## Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `PDFM_MAX_CONCURRENT_OPS` | `0` (unlimited) | Max simultaneous heavy PDF operations (per worker). Set `>0` to bound parallelism/RAM; excess waits, then HTTP 429. |
| `PDFM_OP_WAIT_SECONDS` | `120` | How long excess operations wait before HTTP 429 (only when concurrency limit enabled). |
| `PDFM_MAX_STORAGE_PER_USER_MB` | `0` (unlimited) | Per-user stored-output quota; FIFO eviction only when `>0`. |
| `PDFM_MAX_FILES_PER_USER` | `0` (unlimited) | Max stored outputs per user; FIFO eviction only when `>0`. |
| `PDFM_MAX_THUMBS` | `200` | Preview thumbnails per PDF (`0` = all pages). |
| `PDFM_SESSION_TTL_DAYS` | `30` | Login session lifetime (`0` = never expires). |
| `PDFM_EXTRA_ORIGINS` | — | Extra CORS origins, comma-separated (e.g. tunnel hostname). |
| `PDFM_DB_PATH` | `<project>\pdfmanip.db` | SQLite database location (ignored when `DATABASE_URL` is set). |
| `DATABASE_URL` | — | Postgres connection string (Neon/Supabase/local PG) → Postgres backend. |
| `SUPABASE_URL` + `SUPABASE_SERVICE_ROLE_KEY` | — | Enable Supabase Storage sync for stored files. |
| `SUPABASE_STORAGE_BUCKET` | `pdfmanipulator` | Bucket name (auto-created on first use). |
| `PDFM_STORAGE_ROOT` | `<project>\storage` | Per-user file storage root (local working copies). |
| `TESSDATA_PREFIX` | — | Tesseract data dir (see OCR above). |
| `GEMINI_API_KEY` | — | Enables Gemini answers for Chat-with-PDF (else local/offline). |
| `PDFM_GEMINI_MODEL` | `gemini-2.0-flash` | Gemini model name. |
| `PDFM_LLM_BASE_URL` | — | Local OpenAI-compatible LLM base URL, e.g. `http://localhost:11434/v1` (Ollama). Takes priority over Gemini. |
| `PDFM_LLM_MODEL` | `qwen3:4b` | Local LLM model name. |
| `PDFM_LLM_TIMEOUT` | `120` | LLM/embeddings request timeout (seconds). |
| `PDFM_EMBED_BASE_URL` | — | Embeddings endpoint base (falls back to `PDFM_LLM_BASE_URL`). |
| `PDFM_EMBED_MODEL` | `nomic-embed-text` | Embedding model (Ollama: `ollama pull nomic-embed-text`). |
| `PDFM_EMBED_MAX_CHUNKS` | `1000` | Skip semantic embeddings above this many chunks (TF-IDF only). |
| `PDFM_CHAT_CACHE_DOCS` | `10` | In-memory LRU size for chat indexes (0 = disk only). |

Invisible input-copy orphans (not user outputs) are still purged beyond
1000 files in `app/storage.py` to avoid pointless disk duplication.

## Memory notes (unlimited file sizes)

**Split, Organize, Rotate, Merge, Compress, PDF→Images, Images→PDF,
PDF→Word/Excel/Text, Watermark, Text overlay, Page numbers,
Protect/Unlock, Repair, Extract images, Crop, OCR (text + searchable),
Redact, Form fill/fields, Sign (drawn + certificate), Compare,
Office→PDF, Batch, Summarize (input side) and Chat spool uploads to
disk and process by path, streaming outputs back with `FileResponse`
— their RAM stays bounded even for multi-GB files (PyMuPDF memory-maps
the spooled input; only one page/image is materialized at a time).
Every engine function still accepts plain bytes and returns bytes when
called without `out_path`, so existing callers are unaffected. The image-centric
tools (image resize, passport photo, background removal) and
text/docx→PDF also spool to disk now; PIL/docx/rembg still decode the
image/document in RAM inherently, but the upload is never duplicated
in memory and outputs are written straight to disk and streamed. (Historically, the old bytes engine peaked at ~2.5–4× input
size per concurrent operation — set `PDFM_MAX_CONCURRENT_OPS` to bound
parallelism.)

## Tests

```powershell
.venv\Scripts\python -m unittest discover -s tests -v
```

Starts a throwaway server with isolated temp DB/storage and exercises
auth, merge, text extraction, Bengali doc-to-pdf, EXIF image import,
file list/download/delete, and (if tesseract is present) OCR. The
harness forces SQLite (`DATABASE_URL=disabled-for-tests`), so a local
`.env` pointing at Neon/Postgres is never touched by the tests.

## Layout

- `app/main.py` — FastAPI endpoints, auth guard, optional concurrency limiter, CORS (localhost/LAN http+https)
- `app/pdf_engine.py` — all PDF operations (PyMuPDF/pypdf/pdfplumber/reportlab)
- `app/auth.py` — password hashing (PBKDF2), DB-backed sessions (30-day default expiry, token hashed at rest)
- `app/database.py` — sqlite3 (WAL), schema for users/jobs/sessions
- `app/storage.py` — per-user storage, unique stored names, FIFO cleanup
- `static/index.html` — UI (login/register, tools, My Files)
