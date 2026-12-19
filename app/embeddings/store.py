"""Compact BLOB embedding store and cosine similarity search over SQLModel."""
from __future__ import annotations

import hashlib
import math
import struct
from collections.abc import Sequence
from typing import Any

from sqlmodel import Session, select

from app.models import TextEmbedding, utcnow


def normalise(text: str) -> str:
    """Lowercase and collapse whitespace for stable embedding text hashing."""
    return " ".join((text or "").lower().split())


def text_hash(text: str) -> str:
    """Return the SHA-256 hex digest of the normalised text."""
    return hashlib.sha256(normalise(text).encode("utf-8")).hexdigest()


def _validate_finite_vector(vector: Sequence[float]) -> list[float]:
    if not vector:
        raise ValueError("vector must not be empty")
    out: list[float] = []
    for value in vector:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("vector elements must be finite numbers")
        fval = float(value)
        if not math.isfinite(fval):
            raise ValueError("vector elements must be finite numbers")
        out.append(fval)
    return out


def pack(vector: Sequence[float]) -> bytes:
    """Pack a sequence of floats into little-endian float32 bytes."""
    return struct.pack(f"<{len(vector)}f", *vector)


def unpack(blob: bytes) -> list[float]:
    """Unpack little-endian float32 bytes into a list of Python floats."""
    if not blob:
        return []
    if len(blob) % 4 != 0:
        raise ValueError(f"Invalid embedding vector byte length: {len(blob)}")
    return list(struct.unpack(f"<{len(blob) // 4}f", blob))


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """Compute cosine similarity between two vectors, returning 0.0 on mismatch or zero norm."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    norm_a_sq = 0.0
    norm_b_sq = 0.0
    for xa, xb in zip(a, b, strict=True):
        if (
            isinstance(xa, bool)
            or isinstance(xb, bool)
            or not isinstance(xa, (int, float))
            or not isinstance(xb, (int, float))
        ):
            return 0.0
        fa = float(xa)
        fb = float(xb)
        if not (math.isfinite(fa) and math.isfinite(fb)):
            return 0.0
        dot += fa * fb
        norm_a_sq += fa * fa
        norm_b_sq += fb * fb
    if norm_a_sq <= 0.0 or norm_b_sq <= 0.0:
        return 0.0
    denom = math.sqrt(norm_a_sq) * math.sqrt(norm_b_sq)
    if denom <= 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / denom))


def is_unit(vector: Sequence[float]) -> bool:
    """Return True when ``vector`` is non-empty, finite, and has unit L2 norm."""
    if not vector or not all(
        isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
        for x in vector
    ):
        return False
    return abs(math.sqrt(sum(float(x) * float(x) for x in vector)) - 1.0) < 1e-3


def upsert_embedding(
    session: Session,
    *,
    text: str,
    vector: Sequence[float],
    model: str,
    kind: str,
    entity_id: int | None = None,
) -> TextEmbedding:
    """Idempotently store or update a ``TextEmbedding`` row keyed by ``(text_hash, model)``."""
    cleaned_model = (model or "").strip()
    cleaned_kind = (kind or "").strip()
    if not cleaned_model:
        raise ValueError("model must not be empty")
    if not cleaned_kind:
        raise ValueError("kind must not be empty")

    validated = _validate_finite_vector(vector)
    blob = pack(validated)
    h = text_hash(text)

    existing = session.exec(
        select(TextEmbedding).where(
            TextEmbedding.text_hash == h,
            TextEmbedding.model == cleaned_model,
        )
    ).first()
    if existing is not None:
        existing.vector_blob = blob
        existing.dim = len(validated)
        existing.kind = cleaned_kind
        existing.entity_id = entity_id
        session.add(existing)
        session.flush()
        return existing

    row = TextEmbedding(
        text_hash=h,
        model=cleaned_model,
        kind=cleaned_kind,
        entity_id=entity_id,
        dim=len(validated),
        vector_blob=blob,
        created_at=utcnow(),
    )
    session.add(row)
    session.flush()
    return row


def semantic_search(
    session: Session,
    query_vector: Sequence[float],
    *,
    model: str,
    kind: str | None = None,
    top_k: int = 10,
    min_score: float = 0.25,
) -> list[dict[str, Any]]:
    """Scan ``TextEmbedding`` rows matching ``model`` and return top-scoring cosine matches."""
    cleaned_model = (model or "").strip()
    if not cleaned_model or top_k <= 0 or not query_vector:
        return []
    q_vec = _validate_finite_vector(query_vector)
    if not any(x != 0.0 for x in q_vec):
        return []

    stmt = select(TextEmbedding).where(TextEmbedding.model == cleaned_model)
    if kind is not None:
        stmt = stmt.where(TextEmbedding.kind == kind)

    matches: list[dict[str, Any]] = []
    for row in session.exec(stmt).all():
        if row.dim != len(q_vec):
            continue
        vec = unpack(row.vector_blob)
        score = cosine(q_vec, vec)
        if score >= min_score:
            matches.append(
                {
                    "id": row.id,
                    "kind": row.kind,
                    "entity_id": row.entity_id,
                    "text_hash": row.text_hash,
                    "score": float(score),
                }
            )

    matches.sort(key=lambda item: (-item["score"], item["id"] or 0))
    return matches[: int(top_k)]
