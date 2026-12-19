"""Public document registry, RSS ingestion, scheduled recheck, and source health tracking."""
from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any

import feedparser
import httpx
from sqlmodel import Session, select

from app.documents.extractor import (
    MAX_TEXT_CHARS,
    classify_document_kind,
    compute_content_sha256,
    extract_html_text,
    extract_pdf_text,
    summarize_text_diff,
)
from app.models import (
    DOCUMENT_KINDS,
    DocumentEntityLink,
    DocumentVersion,
    Institution,
    PublicDocument,
    Source,
    SourceType,
    utcnow,
)
from app.net.safe_url import validate_public_https_url
from app.people.normalize import slugify

log = logging.getLogger("documents.service")

_VALID_DOC_KINDS = frozenset(DOCUMENT_KINDS)
_DOC_UID_PREFIX = "GI-DOC"
_FEED_URL_TOKENS = ("/feed", "rss", "xml")
_USER_AGENT = "gov-insights/0.1 (+official-documents)"


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _unique_document_slug(session: Session, title: str) -> str:
    base_slug = slugify(title)[:120].strip("-") or "document"
    existing = set(
        session.exec(select(PublicDocument.slug).where(PublicDocument.slug.like(f"{base_slug}%")))
    )
    if base_slug not in existing:
        return base_slug
    suffix = 2
    while f"{base_slug}-{suffix}" in existing:
        suffix += 1
    return f"{base_slug}-{suffix}"


def _is_official_feed_source(source: Source) -> bool:
    if not source.active or source.source_type != SourceType.OFFICIAL.value:
        return False
    lower_url = (source.url or "").lower()
    return any(token in lower_url for token in _FEED_URL_TOKENS)


def _match_verified_institution(
    institutions: list[Institution],
    *,
    title: str,
    source_name: str,
) -> Institution | None:
    hay = f"{title} {source_name}".lower()
    for inst in institutions:
        name = (inst.name or "").strip().lower()
        if len(name) < 3:
            continue
        if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", hay):
            return inst
    return None


def _extract_entry_text(entry: Any, fallback_title: str) -> tuple[str, str | None]:
    raw_content = ""
    content_blocks = entry.get("content")
    if isinstance(content_blocks, list):
        raw_content = " ".join(
            str(block.get("value") or "") for block in content_blocks if isinstance(block, dict)
        )
    summary_html = str(entry.get("summary") or entry.get("description") or "")
    body_text = extract_html_text(raw_content or summary_html)
    summary_text = extract_html_text(summary_html)[:500] or None
    return (body_text or fallback_title), summary_text


def _entry_published_date(entry: Any) -> date | None:
    stamp = entry.get("published_parsed") or entry.get("updated_parsed")
    if not stamp:
        return None
    try:
        return date(int(stamp[0]), int(stamp[1]), int(stamp[2]))
    except (TypeError, ValueError, IndexError):
        return None


def _is_pdf_response(url: str, content_type: str, body: bytes) -> bool:
    lower_ct = (content_type or "").lower()
    lower_path = (url or "").lower().split("?", 1)[0]
    return "pdf" in lower_ct or lower_path.endswith(".pdf") or body[:5] == b"%PDF-"


def generate_document_uid(session: Session, year: int | None = None) -> str:
    """Allocate the next unique canonical document UID (``GI-DOC-{year}-{seq:04d}``)."""
    yr = year if year is not None else utcnow().year
    stem = f"{_DOC_UID_PREFIX}-{yr}-"

    existing_uids = {
        uid
        for uid in session.exec(
            select(PublicDocument.canonical_uid).where(
                PublicDocument.canonical_uid.is_not(None),  # type: ignore[union-attr]
                PublicDocument.canonical_uid.like(f"{stem}%"),  # type: ignore[union-attr]
            )
        )
        if uid
    }

    max_seq = 0
    for uid in existing_uids:
        suffix = uid[len(stem) :]
        if suffix.isdigit():
            max_seq = max(max_seq, int(suffix))

    seq = max_seq + 1
    while f"{stem}{seq:04d}" in existing_uids:
        seq += 1
    return f"{stem}{seq:04d}"


def upsert_public_document(
    session: Session,
    *,
    url: str,
    title: str,
    raw_text: str,
    mime_type: str = "text/html",
    doc_kind: str | None = None,
    source_id: int | None = None,
    institution_id: int | None = None,
    region_id: int | None = None,
    published_on: date | None = None,
    effective_on: date | None = None,
    summary: str | None = None,
    country_code: str = "NG",
    check_interval_hours: int = 168,
) -> tuple[PublicDocument, bool, bool]:
    """Create or update a ``PublicDocument`` and record a ``DocumentVersion`` only on content change."""
    clean_url = (url or "").strip()
    if not clean_url:
        raise ValueError("url must not be empty")
    clean_title = (title or "").strip() or clean_url
    clean_text = (raw_text or "")[:MAX_TEXT_CHARS]
    content_sha256 = compute_content_sha256(clean_text)

    resolved_kind = (
        doc_kind
        if doc_kind in _VALID_DOC_KINDS
        else classify_document_kind(clean_title, clean_text, clean_url)
    )

    now = utcnow()
    next_check = now + timedelta(hours=check_interval_hours)
    excerpt = clean_text.strip()[:400] or None

    existing = session.exec(select(PublicDocument).where(PublicDocument.url == clean_url)).first()
    if existing is None:
        uid_year = published_on.year if published_on is not None else now.year
        doc = PublicDocument(
            canonical_uid=generate_document_uid(session, year=uid_year),
            slug=_unique_document_slug(session, clean_title),
            title=clean_title,
            doc_kind=resolved_kind,
            source_id=source_id,
            institution_id=institution_id,
            region_id=region_id,
            country_code=country_code or "NG",
            url=clean_url,
            mime_type=mime_type or "text/html",
            content_sha256=content_sha256,
            raw_text=clean_text,
            summary=summary or excerpt,
            published_on=published_on,
            effective_on=effective_on,
            last_checked_at=now,
            next_check_at=next_check,
            check_interval_hours=check_interval_hours,
            version_count=1,
            status="active",
            created_at=now,
            updated_at=now,
        )
        session.add(doc)
        session.flush()

        version = DocumentVersion(
            document_id=doc.id,  # type: ignore[arg-type]
            version_number=1,
            content_sha256=content_sha256,
            byte_size=len(clean_text.encode("utf-8")),
            excerpt=excerpt,
            diff_summary=summarize_text_diff(None, clean_text),
            fetched_at=now,
        )
        session.add(version)
        session.flush()
        return doc, True, False

    existing.last_checked_at = now
    existing.next_check_at = next_check
    existing.check_interval_hours = check_interval_hours
    if not existing.canonical_uid:
        uid_year = published_on.year if published_on is not None else now.year
        existing.canonical_uid = generate_document_uid(session, year=uid_year)
    if clean_title and clean_title != existing.title:
        existing.title = clean_title
    if doc_kind and doc_kind in _VALID_DOC_KINDS:
        existing.doc_kind = doc_kind
    if source_id is not None and existing.source_id is None:
        existing.source_id = source_id
    if institution_id is not None and existing.institution_id is None:
        existing.institution_id = institution_id
    if region_id is not None and existing.region_id is None:
        existing.region_id = region_id
    if published_on is not None and existing.published_on is None:
        existing.published_on = published_on
    if effective_on is not None and existing.effective_on is None:
        existing.effective_on = effective_on
    if summary is not None:
        existing.summary = summary
    if mime_type:
        existing.mime_type = mime_type

    if content_sha256 != existing.content_sha256:
        diff_summary = summarize_text_diff(existing.raw_text, clean_text)
        existing.content_sha256 = content_sha256
        existing.raw_text = clean_text
        existing.version_count = (existing.version_count or 1) + 1
        existing.updated_at = now
        if not existing.summary:
            existing.summary = excerpt
        session.add(existing)
        session.flush()

        version = DocumentVersion(
            document_id=existing.id,  # type: ignore[arg-type]
            version_number=existing.version_count,
            content_sha256=content_sha256,
            byte_size=len(clean_text.encode("utf-8")),
            excerpt=excerpt,
            diff_summary=diff_summary,
            fetched_at=now,
        )
        session.add(version)
        session.flush()
        return existing, False, True

    session.add(existing)
    session.flush()
    return existing, False, False


def link_document_entity(
    session: Session,
    *,
    document_id: int,
    entity_kind: str,
    entity_id: int,
    role: str = "primary_source",
) -> DocumentEntityLink:
    """Idempotently link a ``PublicDocument`` to a domain entity."""
    existing = session.exec(
        select(DocumentEntityLink).where(
            DocumentEntityLink.document_id == document_id,
            DocumentEntityLink.entity_kind == entity_kind,
            DocumentEntityLink.entity_id == entity_id,
            DocumentEntityLink.role == role,
        )
    ).first()
    if existing is not None:
        return existing

    link = DocumentEntityLink(
        document_id=document_id,
        entity_kind=entity_kind,
        entity_id=entity_id,
        role=role,
    )
    session.add(link)
    session.flush()
    return link


def record_source_fetch_result(
    session: Session,
    source: Source,
    *,
    ok: bool,
    http_status: int | None = None,
    error: str | None = None,
) -> None:
    """Record fetch outcome and failure counters on a ``Source`` row."""
    now = utcnow()
    source.last_fetched_at = now
    source.last_http_status = http_status
    if ok:
        source.consecutive_failures = 0
        source.last_success_at = now
        source.last_error = None
    else:
        source.consecutive_failures = (source.consecutive_failures or 0) + 1
        source.last_error = (error or "fetch_failed")[:500]
    session.add(source)
    session.flush()


def ingest_official_rss_documents(
    session: Session,
    *,
    fetcher: Callable[[str], str | bytes] | None = None,
    limit_per_source: int = 15,
) -> dict[str, Any]:
    """Fetch official RSS/Atom feeds, upsert ``PublicDocument`` rows, and track source health."""
    official_sources = [
        src
        for src in session.exec(
            select(Source).where(
                Source.active == True,  # noqa: E712
                Source.source_type == SourceType.OFFICIAL.value,
            )
        )
        if _is_official_feed_source(src)
    ]

    active_institutions = sorted(
        list(session.exec(select(Institution).where(Institution.active == True))),  # noqa: E712
        key=lambda inst: len(inst.name or ""),
        reverse=True,
    )

    stats: dict[str, Any] = {
        "sources_checked": 0,
        "sources_ok": 0,
        "sources_failed": 0,
        "created": 0,
        "version_changed": 0,
        "unchanged": 0,
        "errors": [],
    }

    for source in official_sources:
        stats["sources_checked"] += 1
        http_status: int | None = None
        try:
            if fetcher is not None:
                raw_feed = fetcher(source.url)
                http_status = 200
            else:
                response = httpx.get(
                    source.url,
                    timeout=12.0,
                    follow_redirects=True,
                    headers={"User-Agent": _USER_AGENT},
                )
                http_status = response.status_code
                response.raise_for_status()
                raw_feed = response.content

            parsed = feedparser.parse(raw_feed)
        except httpx.HTTPStatusError as exc:
            err_msg = f"HTTP {exc.response.status_code}: {exc}"[:180]
            log.warning("Official RSS fetch failed for %s: %s", source.slug, err_msg)
            record_source_fetch_result(
                session,
                source,
                ok=False,
                http_status=exc.response.status_code,
                error=err_msg,
            )
            stats["sources_failed"] += 1
            stats["errors"].append({"source": source.slug, "error": err_msg})
            continue
        except Exception as exc:  # noqa: BLE001
            err_msg = f"{type(exc).__name__}: {exc}"[:180]
            log.warning("Official RSS ingest failed for %s: %s", source.slug, err_msg)
            record_source_fetch_result(
                session,
                source,
                ok=False,
                http_status=http_status,
                error=err_msg,
            )
            stats["sources_failed"] += 1
            stats["errors"].append({"source": source.slug, "error": err_msg})
            continue

        entries = list(getattr(parsed, "entries", []) or [])[: max(0, limit_per_source)]
        for entry in entries:
            link = str(entry.get("link") or "").strip()
            if not link:
                continue
            title = extract_html_text(str(entry.get("title") or ""))[:300] or link
            raw_text, summary_text = _extract_entry_text(entry, title)
            published_on = _entry_published_date(entry)

            matched_inst = _match_verified_institution(
                active_institutions,
                title=title,
                source_name=source.name,
            )
            doc, created, version_changed = upsert_public_document(
                session,
                url=link,
                title=title,
                raw_text=raw_text,
                mime_type="text/html",
                source_id=source.id,
                institution_id=matched_inst.id if matched_inst is not None else None,
                published_on=published_on,
                summary=summary_text,
                country_code=source.country_code or "NG",
            )
            if matched_inst is not None and matched_inst.id is not None and doc.id is not None:
                link_document_entity(
                    session,
                    document_id=doc.id,
                    entity_kind="institution",
                    entity_id=matched_inst.id,
                )

            if created:
                stats["created"] += 1
            elif version_changed:
                stats["version_changed"] += 1
            else:
                stats["unchanged"] += 1

        record_source_fetch_result(session, source, ok=True, http_status=http_status)
        stats["sources_ok"] += 1

    session.commit()
    return stats


def recheck_due_documents(
    session: Session,
    *,
    limit: int = 15,
    fetcher: Callable[[str], tuple[int, str, bytes]] | None = None,
) -> dict[str, Any]:
    """Recheck active ``PublicDocument`` rows due for verification and append changed versions."""
    result: dict[str, Any] = {
        "checked": 0,
        "changed": 0,
        "unchanged": 0,
        "broken": 0,
        "errors": [],
    }
    if limit <= 0:
        return result

    now = utcnow()
    candidates = list(
        session.exec(
            select(PublicDocument)
            .where(
                PublicDocument.status == "active",
                PublicDocument.next_check_at.is_not(None),  # type: ignore[union-attr]
            )
            .order_by(PublicDocument.next_check_at.asc())  # type: ignore[union-attr]
        )
    )
    due_docs: list[PublicDocument] = []
    for doc in candidates:
        next_check = _ensure_utc(doc.next_check_at)
        if next_check is not None and next_check <= now:
            due_docs.append(doc)
            if len(due_docs) >= limit:
                break

    for doc in due_docs:
        result["checked"] += 1
        interval = timedelta(hours=doc.check_interval_hours or 168)
        try:
            if fetcher is not None:
                status_code, content_type, body = fetcher(doc.url)
            else:
                validated_url = validate_public_https_url(doc.url)
                response = httpx.get(
                    validated_url,
                    timeout=15.0,
                    follow_redirects=True,
                    headers={"User-Agent": _USER_AGENT},
                )
                status_code = response.status_code
                content_type = response.headers.get("content-type", "")
                body = response.content

            if status_code in (404, 410):
                doc.status = "broken"
                doc.last_checked_at = now
                doc.updated_at = now
                session.add(doc)
                result["broken"] += 1
                continue

            if status_code != 200:
                doc.last_checked_at = now
                doc.next_check_at = now + interval
                session.add(doc)
                result["errors"].append(
                    {"document_id": doc.id, "url": doc.url, "error": f"HTTP {status_code}"}
                )
                continue

            raw_bytes = body if isinstance(body, bytes) else str(body).encode("utf-8")
            if _is_pdf_response(doc.url, content_type, raw_bytes):
                extracted_text, _pages = extract_pdf_text(raw_bytes)
                resolved_mime = "application/pdf"
            else:
                decoded = raw_bytes.decode("utf-8", errors="replace")
                extracted_text = extract_html_text(decoded)
                clean_ct = (content_type or "").split(";", 1)[0].strip()
                resolved_mime = clean_ct or doc.mime_type or "text/html"

            new_sha = compute_content_sha256(extracted_text)
            doc.last_checked_at = now
            doc.next_check_at = now + interval
            doc.mime_type = resolved_mime

            if new_sha != doc.content_sha256:
                diff_summary = summarize_text_diff(doc.raw_text, extracted_text)
                doc.content_sha256 = new_sha
                doc.raw_text = extracted_text
                doc.version_count = (doc.version_count or 1) + 1
                doc.updated_at = now
                session.add(doc)
                session.flush()

                session.add(
                    DocumentVersion(
                        document_id=doc.id,  # type: ignore[arg-type]
                        version_number=doc.version_count,
                        content_sha256=new_sha,
                        byte_size=len(extracted_text.encode("utf-8")),
                        excerpt=extracted_text.strip()[:400] or None,
                        diff_summary=diff_summary,
                        fetched_at=now,
                    )
                )
                result["changed"] += 1
            else:
                session.add(doc)
                result["unchanged"] += 1
        except Exception as exc:  # noqa: BLE001
            err_msg = f"{type(exc).__name__}: {exc}"[:180]
            log.warning("Document recheck failed for %s: %s", doc.url, err_msg)
            doc.last_checked_at = now
            doc.next_check_at = now + interval
            session.add(doc)
            result["errors"].append({"document_id": doc.id, "url": doc.url, "error": err_msg})

    session.commit()
    return result


def source_health_summary(session: Session) -> dict[str, Any]:
    """Return aggregate source health, document inventory counts, and recent versions."""
    sources = list(session.exec(select(Source)))
    docs = list(session.exec(select(PublicDocument)))

    healthy_sources = sum(1 for src in sources if (src.consecutive_failures or 0) == 0)
    degraded_sources = sum(1 for src in sources if 1 <= (src.consecutive_failures or 0) <= 2)
    failing_sources = sum(1 for src in sources if (src.consecutive_failures or 0) >= 3)

    trust_counts = Counter(src.trust_tier or "unknown" for src in sources)
    doc_kind_counts = Counter(doc.doc_kind or "other" for doc in docs)
    broken_documents = sum(1 for doc in docs if doc.status == "broken")

    recent_rows = list(
        session.exec(
            select(DocumentVersion, PublicDocument)
            .join(PublicDocument, DocumentVersion.document_id == PublicDocument.id)
            .order_by(DocumentVersion.fetched_at.desc(), DocumentVersion.id.desc())  # type: ignore[union-attr]
            .limit(10)
        )
    )
    recent_versions = [
        {
            "id": ver.id,
            "document_id": ver.document_id,
            "version_number": ver.version_number,
            "content_sha256": ver.content_sha256,
            "byte_size": ver.byte_size,
            "diff_summary": ver.diff_summary,
            "fetched_at": ver.fetched_at.isoformat() if ver.fetched_at else None,
            "title": doc.title,
            "slug": doc.slug,
            "url": doc.url,
        }
        for ver, doc in recent_rows
    ]

    return {
        "total_sources": len(sources),
        "healthy_sources": healthy_sources,
        "degraded_sources": degraded_sources,
        "failing_sources": failing_sources,
        "by_trust_tier": dict(sorted(trust_counts.items())),
        "total_documents": len(docs),
        "broken_documents": broken_documents,
        "by_doc_kind": dict(sorted(doc_kind_counts.items())),
        "recent_versions": recent_versions,
    }
