FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PDFM_DB_PATH=/data/pdfmanip.db \
    PDFM_STORAGE_ROOT=/data/storage \
    HOME=/tmp

ARG INSTALL_LIBREOFFICE=1

# Tesseract OCR (eng+ben) and LibreOffice (Office→PDF) native deps.
# Set INSTALL_LIBREOFFICE=0 for a slim image (PPTX fallback renderer only).
RUN apt-get update && apt-get install -y --no-install-recommends \
        tesseract-ocr \
        tesseract-ocr-ben \
        fonts-liberation \
        fonts-noto-core \
        curl \
    && if [ "$INSTALL_LIBREOFFICE" = "1" ]; then \
         apt-get install -y --no-install-recommends \
           libreoffice-writer libreoffice-impress libreoffice-calc; \
       fi \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY static ./static
COPY gen_cert.py ./gen_cert.py
COPY README.md ./README.md

RUN mkdir -p /data/storage /app/certs \
    && useradd -m appuser \
    && chown -R appuser:appuser /app /data
USER appuser

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD curl -f http://127.0.0.1:${PORT:-8000}/api/health || exit 1

# Shell form so $PORT (assigned by PaaS hosts like Render/Fly/Railway) is honored.
CMD sh -c 'uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}'
