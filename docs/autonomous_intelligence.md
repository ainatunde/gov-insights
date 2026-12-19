# Gov Insights — Autonomous Government Intelligence Expansion

This document summarizes the reconciled architecture, empirically verified free Nigerian and multilateral source registry, resource budgets, and operational workflows for the **Waves 1–3 Autonomous Government Intelligence Expansion**.

## Core Principles

- **Institutional memory:** Every announcement (project, FEC/SEC decision, policy/circular, bill, court judgment, audit finding, or bilateral agreement) enters a permanent canonical registry linked to officials, institutions, regions, and source documents.
- **Verified live sources first:** Only empirically reachable free sources are seeded as active automated collectors; degraded/timeout portals are documented explicitly and never hard-fail background pipelines.
- **Zero dark UI / Zero paid LLM dependency:** Strict light-first civic editorial UI (`bg-slate-50`, `bg-white`, `#008751` emerald) and deterministic extraction/fingerprinting (`pypdf>=5.0` pure Python + stdlib `html.parser`/`difflib`/`re`).

## Verified Free Source Registry (Probed 2026-12-19)

| Source | Endpoint | Status | Tier |
| :--- | :--- | :--- | :--- |
| World Bank Projects API v2 (NG) | `https://search.worldbank.org/api/v2/projects?format=json&countrycode_exact=NG&rows=25` | HTTP 200 (JSON, 268 NG projects) | `multilateral` |
| World Bank Indicators API v2 (NGA) | `https://api.worldbank.org/v2/country/NGA/indicator/{code}?format=json` | HTTP 200 (`application/json`) | `multilateral` |
| State House Abuja RSS | `https://statehouse.gov.ng/feed/` | HTTP 200 (`application/rss+xml`) | `primary_official` |
| BPP Procurement RSS | `https://www.bpp.gov.ng/feed/` | HTTP 200 (`application/rss+xml`) | `primary_official` |
| NERC Electricity RSS | `https://nerc.gov.ng/feed/` | HTTP 200 (`application/rss+xml`) | `primary_official` |

Currently degraded/unreachable sources (documented, not hard-failed): `budgetoffice.gov.ng` (ConnectTimeout), `opentreasury.gov.ng` (ConnectTimeout), `firs.gov.ng` (ConnectTimeout), `projectsportal.afdb.org` (DNS failure), `api.iatistandard.org` (HTTP 401 key required), `cbn.gov.ng/Documents/circulars.asp` (HTTP 404).

## Resource & Safety Limits

- PDF parsing capped at `10 MB`, `60 pages`, and `100,000` extracted characters via `pypdf>=5.0`.
- SHA-256 content fingerprinting ensures identical re-fetches never create duplicate `DocumentVersion` rows.
- Document re-checks validate outbound URLs via `app.net.safe_url.validate_public_https_url`.
- `JudicialCase` enforces an explicit `is_published_judgment` guard against allegation-only media reports.
- `DiplomaticEngagement` enforces `is_binding_agreement=False` for visits, summits, and delegations.
- `GovernmentDecision` and `ProjectMonitoringRun` preserve silence ≠ failure/non-implementation.

## Wave Summary

- **Wave 1:** `PublicDocument`, `DocumentVersion`, `DocumentEntityLink`, `Source` health metrics, `app/documents/`, 7-hub navigation consolidation, `/documents` UI/API, Guardian Check #15 (`document_and_source_health`).
- **Wave 2:** `GovernmentDecision`, `PolicyRegulation`, `ProcurementAward`/`BudgetAllocation` chain linkage, `app/governance/{decisions,policies}.py`, `app/curation/worldbank.py` (Projects), `follow_the_money_chain()`, `contractor_profile_summary()`, `/decisions`, `/policies`, `decisions-governance-monitor` brief (#14), Guardian Check #16 (`decisions_policies_and_money_integrity`).
- **Wave 3:** `LegislativeBill`, `JudicialCase`, `AuditFinding`, `RegionalIndicator`, `DiplomaticEngagement`, `TextEmbedding` BLOB store (`app/embeddings/store.py`), World Bank Indicators collector, `/legislature`, `/diplomacy`, extended `/judiciary` & `/regions/{slug}`, `legislative-oversight-report` brief (#15), Guardian Check #17 (`specialized_civic_integrity`).

## Acceptance Results & Remaining Limitations (2026-12-19)

- **Live Data Smoke (temp SQLite DB at `9621cb1f806e`):** `3/3` official RSS feeds (`14` docs, `0` errors), `5/5` World Bank NG projects (`5` USD `financing_secured` items, `0` errors), `6/6` World Bank NG indicators (`13` rows, `5` nulls skipped, `0` errors), `2` auto-extracted live `PolicyRegulation` records; all 3 new Guardian checks (`document_and_source_health`, `decisions_policies_and_money_integrity`, `specialized_civic_integrity`) returned `pass`.
- **Full Local CI (`scripts/ci_local.py --full --workers 2`):** Exit `0` — light-theme check (`0` dark classes), Ruff clean, Alembic `upgrade head` (`9621cb1f806e`) + `alembic check` clean, seed idempotent (`6 zones, 37 states, 774 LGAs, 904 institutions, 17 sources, 817 seats`), and `pytest -n 2` (`100 passed, 2 skipped in 446.27s`).
- **Browser E2E (`http://127.0.0.1:18082`):** Passed across Desktop (`1440×900`), Tablet (`768×1024`), and Mobile (`390×844`) with `0` console/page errors and `0` horizontal overflow. Verified `/`, `/documents`, `/documents/{slug}` (direct nav HTTP 200), `/decisions`, `/policies`, `/finance`, `/projects`, `/legislature`, `/judiciary`, `/diplomacy`, and `/regions/lagos` (live World Bank macro indicators table + Coverage Gap Notice).
- **Pending live PostgreSQL 16 re-run:** Docker Desktop's Linux engine was stopped locally, so `tests/test_postgres_integration.py` (updated for `17` Guardian checks) was skipped; re-run with `POSTGRES_TEST_URL` once Docker Desktop is available.
- **Note on `/documents` row click:** The simulated browser click on the first row link stayed on `/documents`, though direct navigation to the exact `href` returned HTTP `200` with full SHA-256 fingerprint and version history (`documents.html` uses a plain `<a href>` anchor).
