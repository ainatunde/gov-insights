# Gov Insights — Projects & Commitments Intelligence

This document summarizes the reconciled architecture, data-source registry, adaptive monitoring strategy, and operational workflows for **Projects & Commitments Intelligence** inside `gov-insights`.

## Design Principles

- **Reuse & extend in place:** Builds directly on `GovernmentProject`, `Institution`, `Official`, `Position`, `AdminRegion`, `EnrichmentTask`, `AlertSubscription`, `AlertEvent`, `Correction`, `GeneratedReport`, and `app/guardian/checks.py` — no parallel entity registries or competing queues.
- **Institutional memory:** Projects, MOUs, investment commitments, financial revisions, and official/company attributions persist across elections, cabinet reshuffles, retirements, and party switches.
- **Financial & epistemic honesty:** Nine distinct financial stages (never equating an announced MOU with financing secured or expenditure incurred), original currencies + FX valuation dates, parent/child anti-double-counting (`counts_toward_totals`), and syndication-collapsed corroboration (`reporting_origin`).
- **Freshness ≠ status:** Absence of recent news never automatically marks a project abandoned or cancelled.

## Canonical Schema Extensions

- `GovernmentProject`: extended with `canonical_uid`, `aliases_json`, `commitment_kind`, `country_code`, `parent_project_id`, `location_text`, `latitude`, `longitude`, `administration_label`, `signed_on`, `original_completion_on`, `revised_completion_on`, `mou_expires_on`, `deliverables`, `beneficiaries`, `financing_structure`, `image_*`, `publication_status`, `last_monitored_at`, `next_monitor_at`, `monitor_cadence_days`, and `counts_toward_totals`.
- `Institution`: extended `INSTITUTION_KINDS` (`dfi`, `foreign_government`, `sovereign_fund`, `consortium`, `ngo`) plus `aliases_json`, `registration_number`, and `domicile_country_code`.
- Child tables: `ProjectRelation`, `ProjectFinancialItem`, `ProjectStatusEvent`, `ProjectOfficialAttribution`, `ProjectOrganizationRole`, and `ProjectMonitoringRun`.

## Adaptive Monitoring Cadence

| Cadence | Criteria |
| :--- | :--- |
| 7 days | Major active projects (≥ ₦50B equivalent) or deadlines/MOU expiry within 60 days |
| 14 days | Active mid-size projects or MOU expiry within 120 days |
| 30 days | Standard announced, awaiting-financing, or delayed records |
| 90 days | Completed, operational, cancelled, or dormant records |

## Verification & Governance

See `app/guardian/checks.py` for automated integrity checks (14 total checks, including 4 dedicated Projects & Commitments checks) covering duplicate detection, missing `canonical_uid`, lifecycle transition validity, completed-without-evidence flags, double-counted financial totals, expired MOUs, overdue monitoring tasks, and prolonged information gaps. Use `reconcile_project_guardian_issues()` to repair eligible issues safely.

## Operational Integration (PC-2 through PC-4)

- **Discovery & Monitoring:** `app/projects/discovery.py` is wired into `app/curation/pipeline.py` alongside 3 infrastructure/MOU/investment `NIGERIA_BEATS` in `app/curation/google_news.py`. `app/projects/monitor.py` provides adaptive follow-up sweeps and historical backfill batches, scheduled daily via `project_followup_monitor` (`04:30 Africa/Lagos`) in `app/scheduler.py`.
- **Insights & Ask:** `app/projects/insights.py` separates `confirmed_facts`, `analytical_observations`, and `methodology_and_limitations`. Integrated into `weekly_governance_changes()` and `ask_gov_insights()` (`_general_lookup_facts()` searches verified `GovernmentProject` records).
- **Public UI & APIs:** Light-first `/projects` explorer, `/projects/{slug}` detail pages, permanent portfolios on `official_detail.html` and `institution_detail.html`, plus REST endpoints under `/api/v1/projects*` and `/api/v1/search`.
- **Pro Reports (13 briefs total):** Added `projects-intelligence-report`, `mou-agreements-monitor`, `investment-commitments-report`, and `commitment-followup-report` in `app/reports/generator.py`.
- **Deduplicated Alerts:** `subscribe_watchlist()` accepts `project_id`, `sector`, and `administration_label`; `dispatch_project_event_alerts()` runs as pipeline stage `project_alerts_dispatch` with SHA-1 `dedupe_key` syndication protection.

## Acceptance Status & Remaining Limitations (PC-5)

- **Local CI (`scripts/ci_local.py --full --workers 2`):** Passed (exit `0`) — light-theme audit (`0` dark classes), Ruff clean, Alembic `upgrade head` (`c9393da8b751`) + `alembic check` clean, idempotent `app.seed` (`6 zones, 37 states, 774 LGAs, 898 institutions, 12 sources, 817 seats`), and `pytest -n 2` (`86 passed, 2 skipped in 186.16s`).
- **Browser E2E (local SQLite server, `127.0.0.1:18081`):** Verified `/projects/second-niger-bridge`, `/projects/lekki-deep-sea-port`, `/projects/mambilla-hydroelectric-power-project-mou`, and `/ask?q=Mambilla` across Desktop (`1440×900`), Tablet (`768×1024`), and Mobile (`390×844`) with `0` console errors, `0` page-level horizontal overflow, and readable header search input (`190px`).
- **Pending live PostgreSQL 16 re-run:** Docker Desktop's Linux engine was stopped during PC-5, so `tests/test_postgres_integration.py` (2 tests, updated for 14 Guardian checks + PC-1..PC-4 flows) was skipped locally. Prior `postgres:16-alpine` verification passed at `7aaa388c76c2` (`2 passed in 18.85s`). Re-run with `POSTGRES_TEST_URL` once Docker Desktop is running.
- **External live source caveats (from Phase 4B.2):** `thecable-ng` RSS returned HTTP `403` (`7/8` RSS feeds succeeded), and Wikidata SPARQL reached query execution after the Wikimedia `User-Agent` update before encountering `ReadTimeout`.
- **Deferred vector sidecar:** Semantic embedding search (`tv-insights` EmbeddingGemma 2 BLOB store) remains deferred until corpus scale warrants it.
