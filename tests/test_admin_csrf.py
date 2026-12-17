"""Tests for AdminCsrfMiddleware origin enforcement and require_admin API key auth."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.config import get_settings


def test_admin_csrf_rejects_cross_origin_and_allows_same_origin(client: TestClient, session: Session):
    _ = session
    evil = client.post(
        "/admin/jobs/reconcile-relations",
        headers={"Origin": "https://evil.example"},
        follow_redirects=False,
    )
    assert evil.status_code == 403

    missing = client.post(
        "/admin/jobs/reconcile-relations",
        follow_redirects=False,
    )
    assert missing.status_code == 403

    same_origin = client.post(
        "/admin/jobs/reconcile-relations",
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert same_origin.status_code == 303
    assert same_origin.headers["location"].startswith("/admin?msg=")


def test_require_admin_enforces_api_key_when_not_debug(
    client: TestClient,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    _ = session
    # 1. debug=False with no ADMIN_API_KEY configured -> 403
    monkeypatch.setenv("DEBUG", "false")
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    get_settings.cache_clear()

    no_key_cfg = client.get("/admin")
    assert no_key_cfg.status_code == 403

    # 2. debug=False with ADMIN_API_KEY configured -> 401 without valid key, 200/303 with valid key
    monkeypatch.setenv("ADMIN_API_KEY", "super-secret-gov-key")
    get_settings.cache_clear()

    missing_hdr = client.get("/admin")
    assert missing_hdr.status_code == 401

    wrong_hdr = client.get("/admin", headers={"X-API-Key": "wrong-key"})
    assert wrong_hdr.status_code == 401

    valid_get = client.get("/admin", headers={"X-API-Key": "super-secret-gov-key"})
    assert valid_get.status_code == 200
    assert "bg-slate-50" in valid_get.text

    valid_post = client.post(
        "/admin/jobs/reconcile-relations",
        headers={"X-API-Key": "super-secret-gov-key"},
        follow_redirects=False,
    )
    assert valid_post.status_code == 303
