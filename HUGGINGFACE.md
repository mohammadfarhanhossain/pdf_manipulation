---
title: PDF Manipulator
emoji: 📄
colorFrom: red
colorTo: yellow
sdk: docker
app_port: 7860
pinned: false
---

# 📄 PDF Manipulator

Free, unlimited local PDF toolkit — merge, split, compress, rotate, OCR
(EN/BN), PDF↔Word/Excel/images, sign (drawn, form-fill, and real PKCS#12
digital), redact, passport photos, background removal, and **Chat with
PDF (AI RAG)** with sources cited page-by-page.

- **Multi-user accounts** with per-user file storage ("My Files").
- **Chat with PDF:** upload once, indexes persistently, then ask
  questions — offline TF-IDF retrieval, optional local LLM / Gemini.
- **No file-size or usage limits**; heavy ops queue safely on small instances.

> Demo notes: this Space runs on free CPU hardware. Data (accounts,
> uploaded/stored files) lives in the container and resets when the
> Space restarts or sleeps — please re-register after a reset.
> LibreOffice-backed conversions (DOCX/XLSX→PDF) are best-effort here;
> PPTX, OCR, and all core PDF tools work fully.
