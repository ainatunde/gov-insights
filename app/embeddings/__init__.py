"""Pure-Python database-backed text embedding store for hybrid semantic retrieval."""
from __future__ import annotations

from app.embeddings.client import EmbeddingClient, get_embedding_client
from app.embeddings.jobs import index_missing_embeddings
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
    "EmbeddingClient",
    "cosine",
    "get_embedding_client",
    "index_missing_embeddings",
    "is_unit",
    "normalise",
    "pack",
    "semantic_search",
    "text_hash",
    "unpack",
    "upsert_embedding",
]
