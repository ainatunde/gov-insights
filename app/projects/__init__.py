"""Project & commitment registry, financial ledger, lifecycle tracking, and attribution."""
from __future__ import annotations

from app.projects.registry import (
    RESPONSIBILITY_SCOPES,
    VALID_STATUS_TRANSITIONS,
    aggregate_financials_deduplicated,
    attribute_official,
    attribute_organization,
    corroboration_excerpt_key,
    generate_canonical_uid,
    is_valid_transition,
    link_projects,
    normalized_host,
    project_financial_breakdown,
    record_financial_item,
    record_status_event,
    reporting_origin,
    resolve_or_create_project,
)

__all__ = [
    "RESPONSIBILITY_SCOPES",
    "VALID_STATUS_TRANSITIONS",
    "aggregate_financials_deduplicated",
    "attribute_official",
    "attribute_organization",
    "corroboration_excerpt_key",
    "generate_canonical_uid",
    "is_valid_transition",
    "link_projects",
    "normalized_host",
    "project_financial_breakdown",
    "record_financial_item",
    "record_status_event",
    "reporting_origin",
    "resolve_or_create_project",
]
