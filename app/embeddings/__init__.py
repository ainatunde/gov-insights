"""Pure-Python database-backed text embedding store for hybrid semantic retrieval."""
from __future__ import annotations

from app.embeddings.store import (
    cosine,
    is_unit,
    normalise,
    pack,
    semantic_search,
    text_hash,
    unpack,
    upsert_embedding,
)

__all__ = [
    "cosine",
    "is_unit",
    "normalise",
    "pack",
    "semantic_search",
    "text_hash",
    "unpack",
    "upsert_embedding",
]
