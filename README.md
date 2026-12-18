# Gov Insights (Nigeria-First Civic & Political Intelligence)

**Gov Insights** transforms fragmented public records, official directories, and live journalism into connected, source-attributed civic intelligence — starting with **Nigeria** (Federal Executive, National Assembly, 36 State Governments + FCT, **Judiciary**, **774 Local Government Areas**, and Federal Agencies).

---

## Core Intelligence Capabilities

- **Who Is There (`Official` & `Institution`)**: Canonical profiles across all tiers of Nigerian governance with deterministic honorific normalization (`Hon. Justice`, `SAN`, `Sen.`, `Rt. Hon.`, `Alhaji`, `Dr.`, `Barr.`, `GCFR`, etc.), duplicate entity merging, and full reference seeding (6 geopolitical zones, 37 states + FCT, **774 LGAs** + 774 LGA Councils, Supreme Court, Court of Appeal, Federal High Court, NICN, NJC, and 37 State/FCT High Courts).
- **Temporal Truth & Statutory Integrity (`app/people/temporal.py`)**:
  - Knowledge-graph (Wikidata) roles without end dates enter as `unknown` until corroborated by live news/official records or operator approval.
  - Deceased officials (`death_year` / `P570`) automatically transition open positions to `historical`.
  - Judicial statutory retirement watch enforces the harmonized **70-year** retirement age across superior courts of record under Nigeria's **Constitution (Fifth Alteration) Act, 2023**.
- **Appointment, Succession & Vacancy Intelligence (`app/people/succession.py`, `/seats`)**:
  - Canonical `seat_slug` tracking and `is_acting` flags unlock predecessor/successor chains, tenure durations, acting vs. substantive badges, and open-seat vacancy monitoring.
  - Reviewable, transactional `OfficeMove` workflow (`/moves`, `/moves.xml` RSS) with verbatim excerpt validation.
- **3-Tier Evidence-Backed Relationship Engine (`app/relationships/`)**:
  - Explicitly separates relationships into three epistemic tiers (`OfficialRelation.evidence_tier`) so shared background never implies personal alliance:
    1. **`documented`** — `appointed_by`, `deputy_to`, `family_of`, `grew_up_together`, and operator-cited ties (`method="owner"`).
    2. **`overlapping_service`** — `served_on_same_bench`, `served_in_same_cabinet`, `served_on_same_committee`, `worked_together`, `same_law_school_cohort`, `same_school_cohort`.
    3. **`shared_attribute`** — `same_school_alumni` (undated), `same_lga_cohort` — displayed with an explicit disclaimer and **excluded from `/connections` shortest-path chains by default** unless opted in (`include_shared=1`).
  - Interactive 1-hop / 2-hop SVG ego-networks on `/officials/{slug}` + BFS path finder & `shared_connections` on `/connections`.
- **Civic Activity, Cross-Carpeting & Media Velocity**:
  - `PartyMembership` timelines tracking dated party-switching (*cross-carpeting*).
  - `ActivityEvent` log for bills, committee hearings, court rulings, election tribunals, and probes (with explicit status labels: `allegation`, `charged`, `acquitted`, `convicted`, `passed`, etc.).
  - 24h/7d media coverage velocity (`app/analytics/velocity.py`) and VADER + Nigerian Pidgin/civic sentiment (`app/sentiment/analyzer.py`).
- **Gov Insights Pro (`/pro`, `/api/v1/pro/*`)**:
  - Tiered institutional entitlements (`FREE`, `PRO`, `ENTERPRISE`) with SHA-256 hashed API/cookie keys (`X-Subscriber-Key` / `gov_pro_key`).
  - Automated `fpdf2` PDF intelligence briefs:
    - *Nigeria Government Intelligence Brief* (`nigeria-government-brief`)
    - *Federal & State Appointments & Succession Tracker* (`appointments-tracker`)
    - *Nigerian Judiciary Intelligence Report* (`judiciary-report`)
    - *National Assembly, Legislative & Party Developments* (`nass-party-monitor`)

---

## Deterministic-First Data Sources (Zero API Keys Required)

- **Wikidata SPARQL & Entities** (`app/curation/wikidata_officials.py`) — `P39` offices/benches, `P69` schools, `P19` birthplace, `P102` parties, `P748` appointed-by, family claims, and `P18` portraits cached locally as WebP.
- **Wikipedia Infobox & Bio Parser** (`app/curation/wikipedia_bio.py`) — deterministic extraction of schools, Nigerian Law School Call-to-Bar year, hometown, and party history.
- **Google News RSS (`en-NG`) & Direct Nigerian News RSS** (`app/curation/google_news.py`, `rss.py`) — real publisher domain extraction, 72h cross-source deduplication, and deterministic headline move parsing (`career_news.py`).
- **GDELT GKG 2.1 (`NI` filter)** (`app/curation/gdelt_gkg.py`) — 15-minute global knowledge graph stream filtered to Nigeria and linked to tracked officials (`GkgArticleOfficial`).
- **Bulk CSV Importer** (`app/curation/bulk_import.py`) — source-attributed batch ingestion for 774 LGA Chairmen, INEC elected lists, and NJC/State Judiciary rosters.

---

## Trust, Legal Safety & Architecture

- **Light-First Civic UI:** 16 mobile-first Jinja2 + Tailwind templates (`#F8FAFC` paper, `#FFFFFF` cards, `#0F172A` ink, Nigerian emerald `#008751`), OpenGraph meta tags, pagination, and CSV exports (`/export/officials.csv`, `/export/judiciary.csv`, `/export/local-governments.csv`).
- **Security & Self-QA:** Mandatory `source_url` attribution, Right-of-Reply Corrections (`/officials/{slug}/correction`), SSRF-pinned webhook alerts + optional SMTP, sliding-window rate limiting, `AdminCsrfMiddleware`, generation-keyed `sharedcache`, Guardian integrity checks (`/api/v1/health`), and Coolify-ready Docker Compose (`web`, `worker`, tuned PostgreSQL 16, split `redis-queue` / `redis-cache`).

---

## Quick Start

```bash
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"

# Apply migrations (or let AUTO_CREATE_SCHEMA=true create tables in dev)
alembic upgrade head

# Seed Nigeria (6 zones, 37 states+FCT, 774 LGAs, courts, ministries, agencies, schools, RSS sources)
python -m app.seed

# Run web server
uvicorn app.main:app --reload
```

Open `http://localhost:8000` for the web UI (`/officials`, `/judiciary`, `/local-governments`, `/seats`, `/connections`, `/pro`, `/admin`) and `http://localhost:8000/docs` for the REST API.

## Local CI Verification

Run the local CI suite (Ruff lint, `alembic upgrade head` + `alembic check` on a throwaway DB, idempotent seed, and pytest):

```bash
# Fast smoke check
python scripts/ci_local.py

# Full parallel CI (recommended on high-capacity machines like ASUS with 8 workers)
python scripts/ci_local.py --full --workers 8
```
