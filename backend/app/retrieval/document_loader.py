"""
Load public-health documents, clean text, chunk, and attach metadata.

Supports .txt, .md, and .pdf (via pypdf). Sample documents are clearly flagged.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Iterator, List, Optional, Any, Dict
from datetime import datetime

from app.models.retrieval import ChunkMetadata, DocumentChunk

logger = logging.getLogger(__name__)

WHITESPACE_RE = re.compile(r"\s+")


def clean_text(text: str) -> str:
    """Normalize whitespace and strip control characters."""
    text = text.replace("\x00", " ")
    text = WHITESPACE_RE.sub(" ", text)
    return text.strip()


def extract_pdf_pages(path: Path) -> List[str]:
    """Extract text page-by-page from a PDF using pypdf.

    Returns a list where each entry is the text for a single PDF page. If pypdf
    is not available, raises a RuntimeError with installation instructions.
    """
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise RuntimeError("pypdf is required for PDF ingestion. Install with: pip install pypdf") from exc
    reader = PdfReader(str(path))
    pages: List[str] = []
    for p_idx, page in enumerate(reader.pages):
        page_text = page.extract_text() or ""

        # If text is short or empty, attempt OCR on the page image to capture
        # infographic/chart text that PDF extractors miss.
        if not page_text or len(page_text.strip()) < 50:
            try:
                # Lazy import heavy OCR deps
                from pdf2image import convert_from_path
                import pytesseract

                images = convert_from_path(str(path), first_page=p_idx + 1, last_page=p_idx + 1, dpi=200)
                if images:
                    ocr_text = pytesseract.image_to_string(images[0])
                    # prefer OCR text if it has content
                    if ocr_text and len(ocr_text.strip()) > len(page_text.strip()):
                        page_text = ocr_text
            except Exception:
                # If OCR libs not installed or fail, keep whatever text we have
                pass

        pages.append(page_text or "")
    return pages


def load_file_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".txt", ".md"}:
        return path.read_text(encoding="utf-8")
    if suffix == ".pdf":
        # concatenate pages for legacy callers
        pages = extract_pdf_pages(path)
        return "\n\n".join(pages)
    raise ValueError(f"Unsupported file type: {suffix}")


def chunk_text(
    text: str,
    chunk_size: int = 500,
    chunk_overlap: int = 100,
) -> List[str]:
    """
    Split text into overlapping character-based chunks.
    Tries to break on sentence boundaries when possible.
    """
    text = clean_text(text)
    if not text:
        return []

    if len(text) <= chunk_size:
        return [text]

    chunks: List[str] = []
    start = 0
    while start < len(text):
        end = min(start + chunk_size, len(text))
        if end < len(text):
            # Prefer breaking at sentence or paragraph boundary
            boundary = max(
                text.rfind(". ", start, end),
                text.rfind("\n", start, end),
                text.rfind("; ", start, end),
            )
            if boundary > start + chunk_size // 2:
                end = boundary + 1

        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)

        if end >= len(text):
            break
        start = max(end - chunk_overlap, start + 1)

    return chunks


def load_manifest(manifest_path: Path) -> List[dict]:
    """Load a documents manifest if present; otherwise return empty list.

    The caller should gracefully fall back to scanning the source directory
    when the manifest is absent.
    """
    if not manifest_path or not manifest_path.exists():
        return []
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    return data.get("documents", [])


def iter_document_chunks(
    source_dir: Path,
    manifest_path: Path,
    chunk_size: int = 500,
    chunk_overlap: int = 100,
) -> Iterator[DocumentChunk]:
    """Yield chunks for every document in the manifest or discovered in the folder.

    If a manifest is present, we prefer it. If not, scan `source_dir` for
    supported files (.pdf, .txt, .md) and generate default metadata.
    """
    entries = load_manifest(manifest_path)

    files_to_process: List[Dict[str, Any]] = []

    if entries:
        # Normalize manifest entries into a processing list
        for entry in entries:
            files_to_process.append({
                "file_name": entry.get("file_name"),
                "document_id": entry.get("document_id") or Path(entry.get("file_name", "")).stem,
                "title": entry.get("title") or Path(entry.get("file_name", "")).stem,
                "source": entry.get("source") or "WHO/CDC",
                "year": entry.get("year") or 2024,
                "disease": entry.get("disease") or "General",
                "url": entry.get("url") or "",
                "is_sample_data": entry.get("is_sample_data", False),
            })
    else:
        # Discover files dynamically
        logger.info("No manifest found at %s — scanning for files in %s", manifest_path, source_dir)
        for path in sorted(source_dir.rglob("*")):
            if not path.is_file():
                continue
            if path.suffix.lower() not in {".pdf", ".txt", ".md"}:
                continue

            # Derive simple defaults from path
            rel = path.relative_to(source_dir)
            stem = rel.stem
            parent = rel.parent.name if rel.parent.name else ""
            inferred_topic = "General"
            name_lower = stem.lower()
            for k in ("dengue", "malaria", "covid", "influenza", "tuberculosis", "tb"):
                if k in name_lower or k in parent.lower():
                    inferred_topic = k.capitalize() if k not in {"covid", "tb"} else ("COVID-19" if k == "covid" else "Tuberculosis")
                    break

            # derive a sensible year from file modification time
            try:
                year = datetime.fromtimestamp(path.stat().st_mtime).year
            except Exception:
                year = 2024

            files_to_process.append({
                "file_name": str(rel),
                "document_id": stem,
                "title": stem.replace("_", " ").title(),
                "source": "WHO/CDC",
                "year": year,
                "disease": inferred_topic,
                "url": "",
                "is_sample_data": False,
            })

    # Process each file, preserving PDF page numbers when available
    for entry in files_to_process:
        file_name = entry["file_name"]
        file_path = source_dir / file_name
        if not file_path.exists():
            logger.warning("Skipping missing file: %s", file_path)
            continue

        logger.info("Loading document: %s", file_name)

        suffix = file_path.suffix.lower()
        doc_id = entry.get("document_id") or Path(file_name).stem
        chunk_counter = 0

        if suffix == ".pdf":
            # extract pages and chunk per page, preserving page numbers
            pages = extract_pdf_pages(file_path)
            for p_idx, page_text in enumerate(pages):
                pieces = chunk_text(page_text, chunk_size=chunk_size, chunk_overlap=chunk_overlap)
                for piece_idx, piece in enumerate(pieces):
                    meta = ChunkMetadata(
                        document_id=doc_id,
                        source=entry.get("source", "WHO/CDC"),
                        title=entry.get("title", Path(file_name).stem),
                        page=p_idx + 1,
                        year=entry.get("year", 2024),
                        disease=entry.get("disease", "General"),
                        url=entry.get("url", ""),
                        chunk_index=chunk_counter,
                        is_sample_data=entry.get("is_sample_data", False),
                        file_name=file_name,
                    )
                    chunk_id = f"{doc_id}_p{p_idx+1}_c{piece_idx:03d}"
                    yield DocumentChunk(chunk_id=chunk_id, text=piece, metadata=meta)
                    chunk_counter += 1

        else:
            # text or markdown: treat as a single flow and mark page=1
            raw_text = load_file_text(file_path)
            pieces = chunk_text(raw_text, chunk_size=chunk_size, chunk_overlap=chunk_overlap)
            for idx, piece in enumerate(pieces):
                meta = ChunkMetadata(
                    document_id=doc_id,
                    source=entry.get("source", "WHO/CDC"),
                    title=entry.get("title", Path(file_name).stem),
                    page=1,
                    year=entry.get("year", 2024),
                    disease=entry.get("disease", "General"),
                    url=entry.get("url", ""),
                    chunk_index=idx,
                    is_sample_data=entry.get("is_sample_data", False),
                    file_name=file_name,
                )
                chunk_id = f"{doc_id}_chunk_{idx:03d}"
                yield DocumentChunk(chunk_id=chunk_id, text=piece, metadata=meta)


def save_processed_chunks(chunks: List[DocumentChunk], output_path: Path) -> None:
    """Persist processed chunks as JSON for inspection/debugging."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    payload = [
        {
            "chunk_id": c.chunk_id,
            "text": c.text,
            "metadata": c.metadata.model_dump(),
        }
        for c in chunks
    ]
    output_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    logger.info("Saved %d processed chunks to %s", len(chunks), output_path)
