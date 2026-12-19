"""Lightweight HTTP client for OpenAI-compatible and Ollama embedding endpoints."""
from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from typing import Any

import httpx

from app.config import get_settings

log = logging.getLogger("embeddings.client")

_MIN_NORM = 1e-12


def _normalize_vector(raw: Any) -> list[float] | None:
    """Validate finite numeric elements and normalize vector to unit L2 length."""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return None
    if not raw:
        return None
    values: list[float] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        fval = float(item)
        if not math.isfinite(fval):
            return None
        values.append(fval)
    norm = math.sqrt(sum(v * v for v in values))
    if not math.isfinite(norm) or norm <= _MIN_NORM:
        return None
    return [v / norm for v in values]


class EmbeddingClient:
    """Resilient embedding client supporting Ollama ``/api/embed`` and OpenAI ``/v1/embeddings``."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        timeout: float = 15.0,
        client: httpx.Client | None = None,
    ) -> None:
        cleaned = (base_url or "").strip().rstrip("/")
        self.base_url = cleaned
        self.model = (model or "").strip()
        self.api_key = (api_key or "").strip()
        self.timeout = float(timeout)
        self._client = client

        if "/api/embed" in cleaned:
            self.endpoint = cleaned
            self._is_ollama = True
        elif cleaned.endswith("/embeddings"):
            self.endpoint = cleaned
            self._is_ollama = False
        elif cleaned:
            self.endpoint = f"{cleaned}/v1/embeddings"
            self._is_ollama = False
        else:
            self.endpoint = ""
            self._is_ollama = False

    def embed(self, text: str) -> list[float] | None:
        """Compute a unit-normalized embedding vector for ``text``, returning ``None`` on any failure."""
        if not self.endpoint or not self.model:
            return None
        if not isinstance(text, str) or not text.strip():
            return None

        payload = {"model": self.model, "input": text}
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        try:
            if self._client is not None:
                if isinstance(self._client, httpx.Client):
                    resp = self._client.post(self.endpoint, json=payload, headers=headers, timeout=self.timeout)
                else:
                    resp = self._client.post(self.endpoint, json=payload, headers=headers)
            else:
                with httpx.Client(timeout=self.timeout) as http_client:
                    resp = http_client.post(self.endpoint, json=payload, headers=headers)

            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                return None

            if self._is_ollama:
                embeddings = data.get("embeddings")
                if not isinstance(embeddings, list) or not embeddings:
                    return None
                raw_vec = embeddings[0]
            else:
                entries = data.get("data")
                if not isinstance(entries, list) or not entries or not isinstance(entries[0], dict):
                    return None
                raw_vec = entries[0].get("embedding")

            return _normalize_vector(raw_vec)
        except Exception as exc:  # noqa: BLE001 - never crash callers when embedding service fails
            log.warning("Embedding request failed (%s): %s", type(exc).__name__, str(exc)[:200])
            return None


def get_embedding_client(settings: Any = None) -> EmbeddingClient | None:
    """Build an ``EmbeddingClient`` from settings, or return ``None`` when ``embeddings_url`` is blank."""
    cfg = settings if settings is not None else get_settings()
    url = str(getattr(cfg, "embeddings_url", "") or "").strip()
    if not url:
        return None
    model = str(getattr(cfg, "embeddings_model", "") or "nomic-embed-text").strip() or "nomic-embed-text"
    api_key = str(getattr(cfg, "embeddings_api_key", "") or "").strip()
    timeout = float(getattr(cfg, "embeddings_timeout_seconds", 15.0) or 15.0)
    return EmbeddingClient(
        base_url=url,
        model=model,
        api_key=api_key,
        timeout=timeout,
    )
