# Gov Insights (Nigeria-First)

Curated, source-attributed civic and political intelligence tracking Nigerian politicians, **judges**, and **federal, state, and local government (774 LGAs)** officials — who is in office, what they are doing right now, what they have done before, and how they are connected.

## Core Principles

- **Mandatory source attribution:** Every position, move, education record, and relationship carries a source name and URL.
- **Temporal truth:** Knowledge-graph (Wikidata) positions without end dates enter as `unknown` until corroborated by live news/official records or operator review.
- **Deterministic-first extraction:** Honorific normalization, regex/gazetteer move parsing with verbatim excerpt verification, and RapidFuzz entity linking run with zero external API keys.
- **Light-first civic UI:** Fast, mobile-first server-rendered HTML on crisp light surfaces with Nigerian civic emerald (`#008751`) accents.

## Quick Start

```bash
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"

# Seed Nigeria (6 zones, 36 states + FCT, 774 LGAs, courts, ministries, agencies, schools, RSS sources)
python -m app.seed

# Run web server
uvicorn app.main:app --reload
```

Open `http://localhost:8000` for the web UI and `http://localhost:8000/docs` for the REST API.
