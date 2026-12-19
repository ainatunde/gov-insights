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

## Zero-Dependency Hardening, Search, Ops & UX Sprint (Items #1–#9, 2026-12-19)

Completed all 9 zero-dependency gaps without adding external dependencies or dark-theme classes:

1. **Unified cross-entity search (`/search` + `/api/v1/search`):** Tabbed light-theme `/search` UI across 11 entity types (`officials`, `institutions`, `regions`, `projects`, `decisions`, `policies`, `documents`, `bills`, `cases`, `audits`, `diplomacy`) with publication gating (`verified` only) and header search pointing to `/search`.
2. **Homepage Waves 1–3 intelligence pulse (`/`):** Upgraded `home.html` with `intel_pulse` summary cards and latest decisions/policies while retaining all existing KPIs and hero search.
3. **Admin console parity (`admin.html`):** Added 7 Wave 1–3/Ops job triggers (`run-documents`, `run-worldbank-projects`, `run-worldbank-indicators`, `run-project-monitor`, `reconcile-projects`, `deliver-alerts`, `index-embeddings`), 5 collapsible `<details>` `require_admin` quick-add forms (`decisions`, `policies`, `bills`, `cases`, `audits`), and the `recent_runs` operational table.
4. **Ops boot, scheduler, RQ tasks & circular-FK fix:** Updated `docker-compose.prod.yml` migrate command to `alembic upgrade head && python -m app.seed`; expanded `app/scheduler.py` to **10** `Africa/Lagos` jobs (`worldbank_projects_sync`, `worldbank_indicators_sync`, `project_guardian_reconcile`, `alert_retry_delivery`); added `app/tasks.py` (`enqueue_or_run()` + pickleable `run_documents_rss_and_recheck_task()`) and `app/worker.py --rq` / `RQ_WORKER=true` mode; added `use_alter=True` on circular FKs in `app/models.py` matching migration `65ea4a5e5e3b` to eliminate SQLAlchemy `SAWarning`.
5. **Alert delivery retry engine (`app/alerts/service.py`):** Implemented exponential backoff retry tracking (`min(retry_count, 6)`), `next_retry_at` clearing on success, `permanently_failed` cap, and `process_alert_retries()`.
6. **Pro Watchlists portal & bulk exports:** Added `/pro/watchlists` (GET/POST/deactivate) and 6 new exports (`/export/{projects,decisions,policies,bills,audits}.csv` and `/export/follow-the-money.json`).
7. **Optional embedding HTTP client & incremental indexer:** Added `app/embeddings/client.py` (Ollama `/api/embed` + OpenAI `/v1/embeddings`, unit-normalized, graceful `None` fallback) and `app/embeddings/jobs.py` (`index_missing_embeddings()` with `text_hash` dedup; no-op when `EMBEDDINGS_URL` is blank).
8. **Wikidata resilience & `/documents` click polish:** Enforced `SPARQL_MAX_PAGE = 25` with halved retry on timeout/429/504, added direct `wbgetentities` helper `sync_wikidata_qids()`, and changed `/documents` row title link to `block py-0.5 ... underline-offset-2 hover:underline`.
9. **Ops tooling & Nigeria SVG map:** Added `scripts/backup_pg.sh` and `scripts/restore_pg.sh` (`set -euo pipefail`), `GET /api/v1/metrics`, and inline SVG 36-states+FCT Nigeria cartogram (`_nigeria_map.html`, `viewBox="0 0 760 430"`) embedded on `/projects` and `/local-governments`.

### Verification Results (Zero-Dependency Sprint)

- **Light-theme check:** `0` dark-theme classes (`bg-slate-950`, `bg-gray-900`, `bg-zinc-950`, `dark:`) across `app/web/templates/*.html`.
- **Full Local CI (`scripts/ci_local.py --full --workers 2`):** Exit `0` — Ruff `All checks passed!`, Alembic `upgrade head` (`9621cb1f806e`) + `alembic check` (`No new upgrade operations detected.`, `0` circular-FK `SAWarning`), seed idempotent (`0` rows added on second run), and pytest **`109 passed, 2 skipped in 486.24s`**.
- **Browser E2E (`http://127.0.0.1:18083`):** All 8 flows passed on Desktop (`1440×900`) and Mobile (`390×844`) with `0` console/page errors and `0` page-level horizontal overflow. Verified `/` `intel_pulse`, header search -> `/search?q=Lagos` + tab switching, inline SVG 37-region Nigeria map on `/projects` (clicking Lagos tile filtered to `/projects?state=lagos`) and `/local-governments`, **direct title click on `/documents`** (navigated cleanly to `/documents/federal-official-gazette-no-42-on-public-procurement`, resolving the earlier Wave 3 quirk), `/pro/watchlists` creation + 6 exports, and `/admin` sign-in + 7 job buttons + 5 quick-add forms + `recent_runs`. (Non-blocking mobile note: quick-nav strip and watchlists table use inner horizontal scroll containers at `390px`.)
- **PostgreSQL 16 caveat:** Docker Desktop's Linux engine remains stopped locally, so the 2 live tests in `tests/test_postgres_integration.py` remain skipped until Docker Desktop is started.
