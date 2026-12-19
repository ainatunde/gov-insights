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

See `app/guardian/checks.py` for automated integrity checks covering duplicate detection, missing `canonical_uid`, lifecycle transition validity, completed-without-evidence flags, double-counted financial totals, expired MOUs, overdue monitoring tasks, and prolonged information gaps.
