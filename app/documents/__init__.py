"""Public document extraction, ingestion, version tracking, and source health."""
from __future__ import annotations

from app.documents.extractor import (
    MAX_PDF_BYTES,
    MAX_PDF_PAGES,
    MAX_TEXT_CHARS,
    classify_document_kind,
    compute_content_sha256,
    extract_html_text,
    extract_pdf_text,
    summarize_text_diff,
)
from app.documents.service import (
    generate_document_uid,
    ingest_official_rss_documents,
    link_document_entity,
    recheck_due_documents,
    record_source_fetch_result,
    source_health_summary,
    upsert_public_document,
)

__all__ = [
    "MAX_PDF_BYTES",
    "MAX_PDF_PAGES",
    "MAX_TEXT_CHARS",
    "classify_document_kind",
    "compute_content_sha256",
    "extract_html_text",
    "extract_pdf_text",
    "generate_document_uid",
    "ingest_official_rss_documents",
    "link_document_entity",
    "recheck_due_documents",
    "record_source_fetch_result",
    "source_health_summary",
    "summarize_text_diff",
    "upsert_public_document",
]
