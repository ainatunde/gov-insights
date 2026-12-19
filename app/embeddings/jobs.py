"""Background indexing job for populating missing ``TextEmbedding`` vectors."""
from __future__ import annotations

from typing import Any

from sqlmodel import Session, select

from app.embeddings.client import EmbeddingClient
from app.embeddings.store import normalise, text_hash, upsert_embedding
from app.models import (
    GovernmentDecision,
    GovernmentProject,
    LegislativeBill,
    Official,
    PolicyRegulation,
    PublicDocument,
    TextEmbedding,
)


def _join_parts(*parts: str | None, max_chars: int = 2000) -> str:
    cleaned = [str(p).strip() for p in parts if p is not None and str(p).strip()]
    text = " | ".join(cleaned)
    return text[:max_chars] if len(text) > max_chars else text


def _project_text(proj: GovernmentProject) -> str:
    return _join_parts(
        proj.title,
        proj.sector,
        proj.commitment_kind,
        proj.location_text,
        proj.contractor_name,
        proj.deliverables,
        proj.summary,
    )


def _document_text(doc: PublicDocument) -> str:
    raw_snippet = (doc.raw_text or "")[:1000] if doc.raw_text else None
    return _join_parts(doc.title, doc.doc_kind, doc.summary, raw_snippet)


def _decision_text(dec: GovernmentDecision) -> str:
    return _join_parts(
        dec.title,
        dec.decision_kind,
        dec.announcing_authority,
        dec.sector,
        dec.summary,
    )


def _policy_text(pol: PolicyRegulation) -> str:
    return _join_parts(
        pol.title,
        pol.policy_kind,
        pol.sector,
        pol.what_changed,
        pol.why_it_matters,
        pol.who_is_affected,
        pol.summary,
    )


def _bill_text(bill: LegislativeBill) -> str:
    return _join_parts(
        bill.bill_number,
        bill.title,
        bill.chamber,
        bill.sector,
        bill.stage,
        bill.summary,
    )


def _official_text(off: Official) -> str:
    return _join_parts(
        off.name,
        off.honorifics,
        off.party_slug,
        off.birth_place,
        off.hometown,
        off.summary,
    )


def index_missing_embeddings(
    session: Session,
    *,
    client: EmbeddingClient | None = None,
    limit_per_kind: int = 50,
) -> dict[str, int]:
    """Index verified records missing from ``TextEmbedding`` for ``client.model``."""
    if client is None:
        return {"indexed": 0, "skipped_existing": 0, "failed": 0, "disabled": 1}

    cap = max(0, int(limit_per_kind))
    existing_hashes: set[str] = {
        h
        for h in session.exec(select(TextEmbedding.text_hash).where(TextEmbedding.model == client.model)).all()
        if h
    }

    sources: list[tuple[str, list[Any], Any]] = [
        (
            "project",
            list(
                session.exec(
                    select(GovernmentProject)
                    .where(GovernmentProject.publication_status == "verified")
                    .order_by(GovernmentProject.id)
                ).all()
            ),
            _project_text,
        ),
        (
            "document",
            list(
                session.exec(
                    select(PublicDocument)
                    .where(PublicDocument.publication_status == "verified")
                    .order_by(PublicDocument.id)
                ).all()
            ),
            _document_text,
        ),
        (
            "decision",
            list(
                session.exec(
                    select(GovernmentDecision)
                    .where(GovernmentDecision.publication_status == "verified")
                    .order_by(GovernmentDecision.id)
                ).all()
            ),
            _decision_text,
        ),
        (
            "policy",
            list(
                session.exec(
                    select(PolicyRegulation)
                    .where(PolicyRegulation.publication_status == "verified")
                    .order_by(PolicyRegulation.id)
                ).all()
            ),
            _policy_text,
        ),
        (
            "bill",
            list(
                session.exec(
                    select(LegislativeBill)
                    .where(LegislativeBill.publication_status == "verified")
                    .order_by(LegislativeBill.id)
                ).all()
            ),
            _bill_text,
        ),
        (
            "official",
            list(
                session.exec(
                    select(Official)
                    .where(
                        Official.active == True,  # noqa: E712
                        Official.publication_status == "verified",
                    )
                    .order_by(Official.id)
                ).all()
            ),
            _official_text,
        ),
    ]

    indexed = 0
    skipped_existing = 0
    failed = 0

    for kind, rows, text_builder in sources:
        attempted_for_kind = 0
        for row in rows:
            if attempted_for_kind >= cap:
                break
            text = text_builder(row)
            if not text or not normalise(text):
                continue
            h = text_hash(text)
            if h in existing_hashes:
                skipped_existing += 1
                continue
            attempted_for_kind += 1
            vec = client.embed(text)
            if vec is None:
                failed += 1
                continue
            upsert_embedding(
                session,
                text=text,
                vector=vec,
                model=client.model,
                kind=kind,
                entity_id=row.id,
            )
            existing_hashes.add(h)
            indexed += 1

    session.commit()
    return {
        "indexed": indexed,
        "skipped_existing": skipped_existing,
        "failed": failed,
        "disabled": 0,
    }
