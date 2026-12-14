---
title: PDF Manipulator
emoji: 📄
colorFrom: red
colorTo: yellow
sdk: gradio
app_file: app.py
python_version: "3.12"
short_description: Free PDF toolkit with OCR and AI chat
pinned: false
---

# 📄 PDF Manipulator (Demo Space)

Free multi-tool PDF demo: merge, split, compress, PDF→images, OCR to text,
searchable OCR PDF, AI summarize, chat with PDF (cited sources), Office→PDF,
image resize, passport photos, and form-field listing.

This is a lightweight Gradio demo of the full app:
**github.com/mohammadfarhanhossain/pdf_manipulation**
The full version (28 tools, accounts, My Files, digital signing,
background removal, streaming chat, semantic search) runs via Docker.

Notes:
- Runs on free ZeroGPU hardware; CPU work never requests the GPU
  (the optional warmup button exercises the GPU path).
- OCR on this Space uses embedded text when available; scanned-page OCR
  needs the Tesseract binary (present in the full Docker app).
- Chat here is offline TF-IDF retrieval; the full app supports local
  LLMs (Ollama) and Gemini for generated answers.
