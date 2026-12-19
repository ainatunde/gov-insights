"""Complete SQLModel schema for gov-insights (Nigeria-first civic & political intelligence)."""
from __future__ import annotations

from datetime import date, datetime, timezone
from enum import Enum

from sqlalchemy import Column, ForeignKey, Integer, UniqueConstraint
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    """Aware UTC timestamp compatible with modern SQLModel UTCDateTime and SQLite/Postgres."""
    return datetime.now(timezone.utc)


REGION_KINDS = ("zone", "state", "lga")
PUBLICATION_STATUSES = ("verified", "probable", "pending_review", "rejected", "merged")
INSTITUTION_KINDS = (
    "ministry",
    "agency",
    "legislature",
    "judiciary",
    "state_government",
    "local_government",
    "political_party",
    "school",
    "university",
    "law_school",
    "military_academy",
    "committee",
    "tribunal",
    "company",
    "dfi",
    "foreign_government",
    "sovereign_fund",
    "consortium",
    "ngo",
    "international_body",
    "other",
)
BRANCHES = (
    "executive",
    "legislative",
    "judicial",
    "local_government",
    "agency",
    "party",
    "military",
    "private",
    "academic",
    "other",
)
MANDATE_KINDS = ("elected", "appointed", "caretaker", "career", "other")
TEMPORAL_STATUSES = ("current", "former", "historical", "unknown")
MOVE_KINDS = (
    "appointment",
    "confirmation",
    "election",
    "swearing_in",
    "resignation",
    "retirement",
    "removal",
    "suspension",
    "transfer",
    "tribunal_assignment",
)
MOVE_STATUSES = ("pending", "approved", "rejected")
MOVE_ORIGINS = ("operator", "extraction")
MOVE_EVIDENCE_KINDS = ("reported", "observation", "operator")
OFFICIAL_RELATIONS = (
    "same_law_school_cohort",
    "same_school_cohort",
    "same_school_alumni",
    "served_on_same_bench",
    "served_in_same_cabinet",
    "served_on_same_committee",
    "worked_together",
    "grew_up_together",
    "same_lga_cohort",
    "appointed_by",
    "deputy_to",
    "family_of",
    "party_ally",
)
RELATION_CONTEXT_KINDS = ("institution", "school", "court", "lga", "hometown", "move", "source")
EVIDENCE_TIERS = ("documented", "overlapping_service", "shared_attribute")
SEAT_OCCUPANCY_STATUSES = (
    "occupied_verified",
    "occupied_acting",
    "confirmed_vacant",
    "disputed",
    "incumbent_unknown",
    "awaiting_verification",
    "abolished",
)
POSITION_EVIDENCE_STANCES = (
    "corroborates_current",
    "confirms_former",
    "contradicts",
    "appointment_announcement",
)
ENRICHMENT_TASK_KINDS = (
    "wikipedia_bio",
    "portrait_cache",
    "wikidata_sync",
    "source_verification",
    "project_followup",
    "project_backfill",
    "document_recheck",
    "decision_followup",
    "policy_followup",
    "indicator_sync",
)
DOCUMENT_KINDS = (
    "gazette",
    "executive_order",
    "circular",
    "press_release",
    "budget",
    "procurement_notice",
    "contract_award",
    "audit_report",
    "bill",
    "judgment",
    "regulatory_notice",
    "development_plan",
    "consultation",
    "project_report",
    "agreement_mou",
    "indicator_dataset",
    "other",
)
DOCUMENT_STATUSES = ("active", "amended", "superseded", "archived", "broken")
SOURCE_TRUST_TIERS = ("primary_official", "multilateral", "civic_open_data", "media")
DECISION_KINDS = (
    "fec_approval",
    "sec_approval",
    "nec_resolution",
    "presidential_directive",
    "executive_order",
    "legislative_resolution",
    "circular",
    "regulatory_ruling",
)
DECISION_IMPLEMENTATION_STATUSES = (
    "announced",
    "directive_issued",
    "in_implementation",
    "implemented",
    "amended",
    "suspended",
    "reversed",
    "status_unconfirmed",
)
POLICY_KINDS = (
    "monetary_circular",
    "regulatory_order",
    "national_policy",
    "tax_fiscal",
    "tariff_pricing",
    "licensing_rule",
    "guideline",
    "consultation",
    "executive_policy",
)
POLICY_STATUSES = (
    "proposed",
    "consultation",
    "approved",
    "effective",
    "amended",
    "suspended",
    "repealed",
    "withdrawn",
)
BUDGET_STAGES = ("proposed", "approved", "revised")
BILL_CHAMBERS = ("senate", "house_of_reps", "joint", "state_assembly")
BILL_STAGES = (
    "introduced",
    "first_reading",
    "second_reading",
    "committee",
    "public_hearing",
    "third_reading",
    "passed",
    "assented",
    "withdrawn",
    "lapsed",
)
JUDICIAL_CASE_KINDS = (
    "constitutional",
    "electoral",
    "judicial_review",
    "public_commercial",
    "administrative",
    "regulatory",
)
JUDICIAL_DISPOSITIONS = (
    "filed",
    "hearing",
    "judgment_reserved",
    "judgment_delivered",
    "on_appeal",
    "final_disposition",
    "struck_out",
)
AUDIT_OVERSIGHT_BODIES = ("oaugf", "pac", "legislative_investigation", "regulator_enforcement", "other")
AUDIT_FINDING_KINDS = ("reported_finding", "pac_recommendation", "formal_determination", "government_response")
AUDIT_FOLLOWUP_STATUSES = (
    "awaiting_followup",
    "disputed",
    "corrective_action_announced",
    "implemented",
    "resolved",
)
DIPLOMATIC_ENGAGEMENT_KINDS = (
    "state_visit",
    "ministerial_meeting",
    "summit",
    "bilateral_agreement",
    "multilateral_agreement",
    "trade_delegation",
    "development_assistance",
)
INDICATOR_DOMAINS = ("economy", "demographics", "education", "health", "energy", "agriculture", "governance")
ENRICHMENT_TASK_STATUSES = (
    "pending",
    "in_progress",
    "completed",
    "failed",
    "skipped",
)
ACTIVITY_KINDS = ("bill", "hearing", "ruling", "tribunal", "probe", "declaration", "statement", "other")
ACTIVITY_STATUSES = (
    "introduced",
    "passed",
    "ongoing",
    "allegation",
    "charged",
    "acquitted",
    "convicted",
    "concluded",
    "reported",
)
PROJECT_COMMITMENT_KINDS = (
    "infrastructure",
    "education_health",
    "energy_power",
    "transport",
    "housing",
    "industrial",
    "agriculture",
    "technology_digital",
    "government_contract",
    "fdi_commitment",
    "mou",
    "bilateral_agreement",
    "ppp",
    "policy_commitment",
    "campaign_promise",
)
PROJECT_STATUSES = (
    "proposed",
    "announced",
    "mou_signed",
    "feasibility",
    "awaiting_regulatory",
    "awaiting_financing",
    "financing_secured",
    "contract_awarded",
    "mobilisation",
    "under_implementation",
    "partially_completed",
    "completed",
    "commissioned",
    "operational",
    "delivering_benefits",
    "delayed",
    "suspended",
    "cancelled",
    "abandoned",
    "mou_expired",
    "status_unconfirmed",
    # Legacy Phase 5 aliases preserved for backward compatibility
    "procurement",
    "in_progress",
    "stalled",
)
FINANCIAL_STAGE_KINDS = (
    "announced_investment",
    "estimated_cost",
    "contract_award",
    "budget_allocation",
    "financing_pledged",
    "financing_secured",
    "released_disbursed",
    "confirmed_expenditure",
    "revised_cost",
)
PROJECT_OFFICIAL_ROLES = (
    "initiated_by",
    "proposed_by",
    "announced_by",
    "negotiated_by",
    "approved_by",
    "signed_by",
    "funded_by",
    "supervised_by",
    "implemented_by",
    "executed_by",
    "commissioned_by",
    "inherited_by",
    "amended_by",
    "cancelled_by",
)
PROJECT_ORG_ROLES = (
    "announcing_authority",
    "implementing_authority",
    "supervising_ministry",
    "funding_institution",
    "contractor",
    "subcontractor",
    "mou_partner",
    "investor",
    "joint_venture_partner",
    "foreign_government",
    "regulator",
    "auditor",
)
PROJECT_RELATION_KINDS = (
    "parent_of",
    "expansion_of",
    "converted_to_project",
    "implements_agreement",
    "amends",
    "supersedes",
    "co_funded_with",
)
PROJECT_VERIFICATION_STATUSES = (
    "official_claim",
    "independently_corroborated",
    "unverified",
    "conflicting",
    "verified_documentary",
)
ELECTION_KINDS = (
    "presidential",
    "gubernatorial",
    "senatorial",
    "house_of_reps",
    "state_assembly",
    "lga_chairmanship",
    "bye_election",
)


class SourceType(str, Enum):
    RSS = "rss"
    GOOGLE_NEWS = "google_news"
    GDELT = "gdelt"
    WIKIDATA = "wikidata"
    OFFICIAL = "official"


class Country(SQLModel, table=True):
    code: str = Field(primary_key=True, max_length=8)
    name: str = Field(index=True)
    timezone: str = Field(default="Africa/Lagos")
    active: bool = Field(default=True, index=True)


class AdminRegion(SQLModel, table=True):
    """3-tier administrative geography: geopolitical zone -> state/FCT -> LGA."""

    id: int | None = Field(default=None, primary_key=True)
    slug: str = Field(index=True, unique=True)
    name: str = Field(index=True)
    kind: str = Field(index=True, description="zone | state | lga")
    code: str | None = Field(default=None, index=True)
    country_code: str = Field(default="NG", foreign_key="country.code", index=True)
    parent_id: int | None = Field(default=None, foreign_key="adminregion.id", index=True)
    capital: str | None = None
    wikidata_qid: str | None = Field(default=None, index=True)


class Official(SQLModel, table=True):
    """A politician, judge, or public official tracked across tiers."""

    id: int | None = Field(default=None, primary_key=True)
    slug: str = Field(index=True, unique=True)
    name: str = Field(index=True)
    normalized_name: str = Field(index=True)
    aliases_json: str = Field(default="[]")
    honorifics: str | None = None
    wikidata_qid: str | None = Field(default=None, index=True)
    wikipedia_title: str | None = None
    portrait_url: str | None = None
    portrait_path: str | None = None
    birth_year: int | None = Field(default=None, index=True)
    death_year: int | None = Field(default=None, index=True)
    birth_place: str | None = None
    hometown: str | None = Field(default=None, index=True)
    state_region_id: int | None = Field(default=None, foreign_key="adminregion.id", index=True)
    lga_region_id: int | None = Field(default=None, foreign_key="adminregion.id", index=True)
    party_slug: str | None = Field(default=None, index=True)
    bar_call_year: int | None = Field(default=None, index=True)
    summary: str | None = None
    entity_type: str = Field(default="person", index=True)
    publication_status: str = Field(default="verified", index=True)
    merged_into_id: int | None = Field(default=None, foreign_key="official.id", index=True)
    active: bool = Field(default=True, index=True)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Institution(SQLModel, table=True):
    """Ministry, legislature, court, state government, LGA council, agency, party, or school."""

    id: int | None = Field(default=None, primary_key=True)
    slug: str = Field(index=True, unique=True)
    name: str = Field(index=True)
    normalized_name: str = Field(index=True)
    aliases_json: str = Field(default="[]")
    kind: str = Field(index=True)
    parent_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    country_code: str = Field(default="NG", foreign_key="country.code", index=True)
    domicile_country_code: str | None = Field(default=None, index=True)
    registration_number: str | None = Field(default=None, index=True)
    region_id: int | None = Field(default=None, foreign_key="adminregion.id", index=True)
    website: str | None = None
    wikidata_qid: str | None = Field(default=None, index=True)
    description: str | None = None
    active: bool = Field(default=True, index=True)
    created_at: datetime = Field(default_factory=utcnow)


class OfficeSeat(SQLModel, table=True):
    """Canonical national, state, judicial, or LGA office seat independent of individual holders."""

    id: int | None = Field(default=None, primary_key=True)
    slug: str = Field(index=True, unique=True)
    title: str = Field(index=True)
    institution_id: int = Field(foreign_key="institution.id", index=True)
    region_id: int | None = Field(default=None, foreign_key="adminregion.id", index=True)
    branch: str = Field(default="executive", index=True)
    mandate_kind: str = Field(default="appointed", index=True)
    expected_occupants: int = Field(default=1)
    occupancy_status: str = Field(default="incumbent_unknown", index=True)
    status_note: str | None = None
    last_verified_at: datetime | None = Field(default=None, index=True)
    created_at: datetime = Field(default_factory=utcnow)


class Position(SQLModel, table=True):
    """A public, judicial, legislative, LGA, or party office held now or previously."""

    id: int | None = Field(default=None, primary_key=True)
    official_id: int = Field(foreign_key="official.id", index=True)
    institution_id: int = Field(foreign_key="institution.id", index=True)
    seat_id: int | None = Field(default=None, foreign_key="officeseat.id", index=True)
    title: str = Field(index=True)
    seat_slug: str | None = Field(default=None, index=True)
    is_acting: bool = Field(default=False, index=True)
    branch: str = Field(default="executive", index=True)
    mandate_kind: str = Field(default="appointed", index=True)
    started_on: date | None = Field(default=None, index=True)
    ended_on: date | None = Field(default=None, index=True)
    temporal_status: str = Field(default="unknown", index=True)
    temporal_basis: str | None = None
    source_name: str
    source_url: str | None = None
    last_confirmed_at: datetime | None = Field(default=None, index=True)
    created_at: datetime = Field(default_factory=utcnow)


class PositionEvidence(SQLModel, table=True):
    """Durable, position-specific evidence corroborating or contradicting tenure."""

    id: int | None = Field(default=None, primary_key=True)
    position_id: int = Field(foreign_key="position.id", index=True)
    source_name: str
    source_url: str | None = None
    excerpt: str = ""
    stance: str = Field(default="corroborates_current", index=True)
    published_at: datetime | None = Field(default=None, index=True)
    retrieved_at: datetime = Field(default_factory=utcnow, index=True)


class OfficeMove(SQLModel, table=True):
    """Reviewable appointment, confirmation, election, resignation, or retirement."""

    id: int | None = Field(default=None, primary_key=True)
    official_id: int = Field(foreign_key="official.id", index=True)
    from_position_id: int | None = Field(default=None, foreign_key="position.id", index=True)
    to_institution_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    to_title: str | None = None
    to_seat_slug: str | None = Field(default=None, index=True)
    to_is_acting: bool = Field(default=False)
    to_branch: str | None = None
    to_mandate_kind: str = Field(default="appointed")
    move_kind: str = Field(default="appointment", index=True)
    effective_on: date | None = Field(default=None, index=True)
    source_name: str
    source_url: str | None = None
    source_excerpt: str | None = None
    origin: str = Field(default="extraction", index=True)
    evidence_kind: str = Field(default="reported", index=True)
    status: str = Field(default="pending", index=True)
    auto_approved: bool = Field(default=False)
    resulting_position_id: int | None = Field(default=None, foreign_key="position.id")
    reviewed_at: datetime | None = Field(default=None, index=True)
    review_note: str | None = None
    created_at: datetime = Field(default_factory=utcnow, index=True)


class EducationRecord(SQLModel, table=True):
    """School, university, law school, or military academy attendance for cohort matching."""

    __table_args__ = (
        UniqueConstraint("official_id", "institution_id", "degree", "start_year", name="uq_education_claim"),
    )

    id: int | None = Field(default=None, primary_key=True)
    official_id: int = Field(foreign_key="official.id", index=True)
    institution_id: int = Field(foreign_key="institution.id", index=True)
    degree: str | None = None
    field_of_study: str | None = None
    start_year: int | None = Field(default=None, index=True)
    end_year: int | None = Field(default=None, index=True)
    source_name: str
    source_url: str | None = None
    wikidata_claim_id: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class OfficialRelation(SQLModel, table=True):
    """Evidence-backed relationship edge between two officials (official_a_id < official_b_id)."""

    __table_args__ = (UniqueConstraint("relation_key", name="uq_officialrelation_key"),)

    id: int | None = Field(default=None, primary_key=True)
    relation_key: str = Field(index=True)
    official_a_id: int = Field(foreign_key="official.id", index=True)
    official_b_id: int = Field(foreign_key="official.id", index=True)
    relation: str = Field(index=True)
    evidence_tier: str = Field(default="overlapping_service", index=True)
    is_directed: bool = Field(default=False)
    direction_source_id: int | None = Field(default=None, foreign_key="official.id")
    context_kind: str = Field(index=True)
    context_id: int | None = Field(default=None, index=True)
    context_label: str = ""
    overlap_start_year: int | None = None
    overlap_end_year: int | None = None
    temporal_status: str = Field(default="unknown")
    evidence: str = Field(default="{}")
    source_url: str | None = None
    method: str = Field(default="rule", index=True)
    confidence: float = Field(default=0.0, index=True)
    status: str = Field(default="shown", index=True)
    reason: str | None = None
    first_seen_at: datetime = Field(default_factory=utcnow)
    decided_at: datetime = Field(default_factory=utcnow, index=True)


class Source(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    slug: str = Field(index=True, unique=True)
    name: str
    source_type: str = Field(default=SourceType.RSS.value, index=True)
    trust_tier: str = Field(default="media", index=True)
    url: str
    country_code: str = Field(default="NG", foreign_key="country.code", index=True)
    weight: float = Field(default=1.0)
    active: bool = Field(default=True, index=True)
    consecutive_failures: int = Field(default=0)
    last_http_status: int | None = Field(default=None)
    last_success_at: datetime | None = Field(default=None)
    check_interval_minutes: int = Field(default=60)
    last_fetched_at: datetime | None = None
    last_error: str | None = None


class PublicDocument(SQLModel, table=True):
    """Unified official/multilateral public document with SHA-256 fingerprinting and recheck schedule."""

    id: int | None = Field(default=None, primary_key=True)
    canonical_uid: str | None = Field(default=None, index=True, unique=True)
    slug: str = Field(index=True, unique=True)
    title: str = Field(index=True)
    doc_kind: str = Field(default="other", index=True)
    source_id: int | None = Field(default=None, foreign_key="source.id", index=True)
    institution_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    region_id: int | None = Field(default=None, foreign_key="adminregion.id", index=True)
    country_code: str = Field(default="NG", foreign_key="country.code", index=True)
    url: str = Field(index=True, unique=True)
    mime_type: str = Field(default="text/html")
    content_sha256: str = Field(default="", index=True)
    raw_text: str | None = None
    summary: str | None = None
    published_on: date | None = Field(default=None, index=True)
    effective_on: date | None = Field(default=None, index=True)
    last_checked_at: datetime | None = Field(default=None, index=True)
    next_check_at: datetime | None = Field(default=None, index=True)
    check_interval_hours: int = Field(default=168)
    version_count: int = Field(default=1)
    publication_status: str = Field(default="verified", index=True)
    status: str = Field(default="active", index=True)
    created_at: datetime = Field(default_factory=utcnow, index=True)
    updated_at: datetime = Field(default_factory=utcnow, index=True)


class DocumentVersion(SQLModel, table=True):
    """Immutable snapshot metadata recorded whenever a PublicDocument's content SHA-256 changes."""

    id: int | None = Field(default=None, primary_key=True)
    document_id: int = Field(foreign_key="publicdocument.id", index=True)
    version_number: int = Field(default=1)
    content_sha256: str = Field(index=True)
    byte_size: int = Field(default=0)
    excerpt: str | None = None
    diff_summary: str | None = None
    fetched_at: datetime = Field(default_factory=utcnow, index=True)


class DocumentEntityLink(SQLModel, table=True):
    """Many-to-many link connecting a PublicDocument to officials, institutions, projects, or decisions."""

    __table_args__ = (
        UniqueConstraint("document_id", "entity_kind", "entity_id", "role", name="uq_doc_entity_link"),
    )

    id: int | None = Field(default=None, primary_key=True)
    document_id: int = Field(foreign_key="publicdocument.id", index=True)
    entity_kind: str = Field(index=True)
    entity_id: int = Field(index=True)
    role: str = Field(default="primary_source")
    created_at: datetime = Field(default_factory=utcnow)


class CuratedItem(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("url", name="uq_curateditem_url"),)

    id: int | None = Field(default=None, primary_key=True)
    source_id: int = Field(foreign_key="source.id", index=True)
    external_id: str | None = Field(default=None, index=True)
    title: str
    url: str
    publisher_domain: str = Field(default="", index=True)
    summary: str | None = None
    published_at: datetime | None = Field(default=None, index=True)
    fetched_at: datetime = Field(default_factory=utcnow, index=True)
    sentiment_score: float = Field(default=0.0)
    sentiment_label: str = Field(default="neutral", index=True)
    country_code: str = Field(default="NG", index=True)
    category: str = Field(default="governance", index=True)


class CuratedItemOfficial(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("item_id", "official_id", name="uq_item_official"),)

    id: int | None = Field(default=None, primary_key=True)
    item_id: int = Field(foreign_key="curateditem.id", index=True)
    official_id: int = Field(foreign_key="official.id", index=True)
    match_method: str = Field(default="exact")
    confidence: float = Field(default=1.0)


class GkgArticle(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("gkg_record_id", name="uq_gkg_record_id"),)

    id: int | None = Field(default=None, primary_key=True)
    gkg_record_id: str = Field(index=True)
    published_at: datetime | None = Field(default=None, index=True)
    domain: str = Field(default="", index=True)
    url: str = Field(index=True)
    title: str = ""
    themes_json: str = Field(default="[]")
    locations_json: str = Field(default="[]")
    persons_json: str = Field(default="[]")
    organizations_json: str = Field(default="[]")
    tone: float = Field(default=0.0)
    nigeria_mentions: int = Field(default=0)
    fetched_at: datetime = Field(default_factory=utcnow, index=True)


class AlertSubscription(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    email: str | None = Field(default=None, index=True)
    webhook_url: str | None = None
    official_id: int | None = Field(default=None, foreign_key="official.id", index=True)
    institution_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    region_id: int | None = Field(default=None, foreign_key="adminregion.id", index=True)
    project_id: int | None = Field(default=None, foreign_key="governmentproject.id", index=True)
    sector: str | None = Field(default=None, index=True)
    administration_label: str | None = Field(default=None, index=True)
    keyword: str | None = Field(default=None, index=True)
    unsubscribe_token: str | None = Field(default=None, index=True)
    digest_mode: str = Field(default="instant")
    last_dispatched_at: datetime | None = Field(default=None)
    active: bool = Field(default=True, index=True)
    created_at: datetime = Field(default_factory=utcnow)


class AlertEvent(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    subscription_id: int = Field(foreign_key="alertsubscription.id", index=True)
    title: str
    body: str
    url: str | None = None
    dedupe_key: str | None = Field(default=None, index=True)
    status: str = Field(default="queued", index=True)
    retry_count: int = Field(default=0)
    next_retry_at: datetime | None = Field(default=None, index=True)
    created_at: datetime = Field(default_factory=utcnow, index=True)


class Correction(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    official_id: int | None = Field(default=None, foreign_key="official.id", index=True)
    institution_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    project_id: int | None = Field(default=None, foreign_key="governmentproject.id", index=True)
    claim_summary: str
    correction_text: str
    evidence_url: str | None = None
    submitter_name: str | None = None
    submitter_email: str | None = None
    status: str = Field(default="pending", index=True)
    review_note: str | None = None
    created_at: datetime = Field(default_factory=utcnow, index=True)
    reviewed_at: datetime | None = None


class SystemSetting(SQLModel, table=True):
    key: str = Field(primary_key=True)
    value: str
    updated_at: datetime = Field(default_factory=utcnow)


class OperationalRun(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    job_name: str = Field(index=True)
    status: str = Field(default="running", index=True)
    started_at: datetime = Field(default_factory=utcnow, index=True)
    finished_at: datetime | None = None
    summary_json: str = Field(default="{}")
    error: str | None = None


class PartyMembership(SQLModel, table=True):
    """Dated political party affiliation / cross-carpeting history."""

    id: int | None = Field(default=None, primary_key=True)
    official_id: int = Field(foreign_key="official.id", index=True)
    party_slug: str = Field(index=True)
    party_institution_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    started_on: date | None = Field(default=None, index=True)
    ended_on: date | None = Field(default=None, index=True)
    source_name: str
    source_url: str | None = None
    note: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class ActivityEvent(SQLModel, table=True):
    """Structured civic activity: bills, hearings, rulings, tribunals, probes."""

    id: int | None = Field(default=None, primary_key=True)
    official_id: int = Field(foreign_key="official.id", index=True)
    institution_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    kind: str = Field(default="other", index=True)
    status: str = Field(default="reported", index=True)
    title: str
    summary: str | None = None
    event_date: date | None = Field(default=None, index=True)
    source_name: str
    source_url: str | None = None
    created_at: datetime = Field(default_factory=utcnow, index=True)


class GkgArticleOfficial(SQLModel, table=True):
    """Links GDELT GKG articles to tracked officials."""

    __table_args__ = (UniqueConstraint("article_id", "official_id", name="uq_gkg_official"),)

    id: int | None = Field(default=None, primary_key=True)
    article_id: int = Field(foreign_key="gkgarticle.id", index=True)
    official_id: int = Field(foreign_key="official.id", index=True)
    created_at: datetime = Field(default_factory=utcnow)


ORG_TYPES = (
    "media",
    "law_firm",
    "bank_investor",
    "diplomatic",
    "ngo",
    "government",
    "university",
    "consulting",
    "other",
)


class SubscriberKey(SQLModel, table=True):
    """Gov Insights Pro / Enterprise institutional API & web subscriber key."""

    id: int | None = Field(default=None, primary_key=True)
    org_name: str
    org_type: str = Field(default="other", index=True)
    email: str = Field(index=True)
    key_hash: str = Field(index=True, unique=True)
    key_prefix: str
    plan_tier: str = Field(default="pro", index=True)
    active: bool = Field(default=True, index=True)
    created_at: datetime = Field(default_factory=utcnow)


class GeneratedReport(SQLModel, table=True):
    """Metadata for generated Gov Insights Pro PDF intelligence briefs."""

    id: int | None = Field(default=None, primary_key=True)
    report_type: str = Field(index=True)
    period_label: str = Field(index=True)
    period_start: date | None = Field(default=None, index=True)
    period_end: date | None = Field(default=None, index=True)
    title: str
    file_path: str
    bytes_size: int = 0
    summary_json: str = Field(default="{}")
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ProInquiry(SQLModel, table=True):
    """Subscription inquiries for Gov Insights Pro."""

    id: int | None = Field(default=None, primary_key=True)
    org_name: str
    org_type: str = Field(default="other", index=True)
    contact_name: str
    email: str = Field(index=True)
    needs: str = ""
    status: str = Field(default="new", index=True)
    created_at: datetime = Field(default_factory=utcnow, index=True)


class EnrichmentTask(SQLModel, table=True):
    """Persistent autonomous enrichment queue item for officials and seats."""

    id: int | None = Field(default=None, primary_key=True)
    target_kind: str = Field(default="official", index=True)
    official_id: int | None = Field(default=None, foreign_key="official.id", index=True)
    seat_id: int | None = Field(default=None, foreign_key="officeseat.id", index=True)
    project_id: int | None = Field(default=None, foreign_key="governmentproject.id", index=True)
    task_kind: str = Field(index=True)
    status: str = Field(default="pending", index=True)
    priority: int = Field(default=50, index=True)
    attempts: int = Field(default=0)
    max_attempts: int = Field(default=3)
    next_attempt_at: datetime | None = Field(default=None, index=True)
    last_attempted_at: datetime | None = Field(default=None)
    completed_at: datetime | None = Field(default=None)
    last_error: str | None = Field(default=None)
    decision_log: str = Field(default="")
    created_at: datetime = Field(default_factory=utcnow, index=True)
    updated_at: datetime = Field(default_factory=utcnow, index=True)


class BudgetAllocation(SQLModel, table=True):
    """Public budget allocation, release, and expenditure record."""

    id: int | None = Field(default=None, primary_key=True)
    fiscal_year: int = Field(index=True)
    stage: str = Field(default="approved", index=True)
    institution_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    region_id: int | None = Field(default=None, foreign_key="adminregion.id", index=True)
    project_id: int | None = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("governmentproject.id", name="fk_budgetallocation_project_id", use_alter=True),
            nullable=True,
            index=True,
        ),
    )
    document_id: int | None = Field(default=None, foreign_key="publicdocument.id", index=True)
    sector: str = Field(default="general", index=True)
    budget_code: str | None = Field(default=None, index=True)
    title: str = Field(index=True)
    allocated_ngn: float = Field(default=0.0)
    released_ngn: float | None = Field(default=None)
    expended_ngn: float | None = Field(default=None)
    source_name: str
    source_url: str | None = None
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ProcurementAward(SQLModel, table=True):
    """Public procurement contract award record."""

    id: int | None = Field(default=None, primary_key=True)
    reference_code: str | None = Field(default=None, index=True)
    title: str = Field(index=True)
    institution_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    contractor_institution_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    budget_allocation_id: int | None = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("budgetallocation.id", name="fk_procurementaward_budget_allocation_id", use_alter=True),
            nullable=True,
            index=True,
        ),
    )
    project_id: int | None = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("governmentproject.id", name="fk_procurementaward_project_id", use_alter=True),
            nullable=True,
            index=True,
        ),
    )
    document_id: int | None = Field(default=None, foreign_key="publicdocument.id", index=True)
    region_id: int | None = Field(default=None, foreign_key="adminregion.id", index=True)
    approving_official_id: int | None = Field(default=None, foreign_key="official.id", index=True)
    contractor_name: str = Field(index=True)
    contractor_rc_number: str | None = Field(default=None, index=True)
    currency: str = Field(default="NGN", max_length=8)
    fx_rate_to_ngn: float | None = None
    amount_ngn: float = Field(default=0.0)
    award_date: date | None = Field(default=None, index=True)
    procurement_method: str = Field(default="open_competitive", index=True)
    status: str = Field(default="awarded", index=True)
    source_name: str
    source_url: str | None = None
    created_at: datetime = Field(default_factory=utcnow, index=True)


class GovernmentDecision(SQLModel, table=True):
    """Permanent registry of FEC/SEC/NEC approvals, presidential directives, and executive orders."""

    id: int | None = Field(default=None, primary_key=True)
    canonical_uid: str | None = Field(default=None, index=True, unique=True)
    slug: str = Field(index=True, unique=True)
    title: str = Field(index=True)
    decision_kind: str = Field(default="fec_approval", index=True)
    announcing_authority: str = Field(default="Federal Executive Council")
    institution_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    region_id: int | None = Field(default=None, foreign_key="adminregion.id", index=True)
    official_id: int | None = Field(default=None, foreign_key="official.id", index=True)
    document_id: int | None = Field(default=None, foreign_key="publicdocument.id", index=True)
    project_id: int | None = Field(default=None, foreign_key="governmentproject.id", index=True)
    sector: str = Field(default="governance", index=True)
    decision_date: date | None = Field(default=None, index=True)
    effective_on: date | None = Field(default=None, index=True)
    implementation_status: str = Field(default="announced", index=True)
    implementation_requirements: str | None = None
    summary: str | None = None
    administration_label: str | None = Field(default=None, index=True)
    verification_status: str = Field(default="official_claim", index=True)
    publication_status: str = Field(default="verified", index=True)
    source_name: str
    source_url: str | None = None
    last_verified_at: datetime | None = Field(default=None, index=True)
    next_followup_at: datetime | None = Field(default=None, index=True)
    created_at: datetime = Field(default=utcnow, index=True)
    updated_at: datetime = Field(default=utcnow, index=True)


class PolicyRegulation(SQLModel, table=True):
    """Permanent registry of government policies, regulatory circulars, orders, and rules."""

    id: int | None = Field(default=None, primary_key=True)
    canonical_uid: str | None = Field(default=None, index=True, unique=True)
    slug: str = Field(index=True, unique=True)
    title: str = Field(index=True)
    policy_kind: str = Field(default="regulatory_order", index=True)
    regulator_institution_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    region_id: int | None = Field(default=None, foreign_key="adminregion.id", index=True)
    document_id: int | None = Field(default=None, foreign_key="publicdocument.id", index=True)
    replaces_policy_id: int | None = Field(default=None, foreign_key="policyregulation.id", index=True)
    sector: str = Field(default="general", index=True)
    reference_code: str | None = Field(default=None, index=True)
    status: str = Field(default="proposed", index=True)
    announced_on: date | None = Field(default=None, index=True)
    effective_on: date | None = Field(default=None, index=True)
    what_changed: str | None = None
    why_it_matters: str | None = None
    who_is_affected: str | None = None
    outstanding_requirements: str | None = None
    summary: str | None = None
    verification_status: str = Field(default="official_claim", index=True)
    publication_status: str = Field(default="verified", index=True)
    source_name: str
    source_url: str | None = None
    last_verified_at: datetime | None = Field(default=None, index=True)
    next_followup_at: datetime | None = Field(default=None, index=True)
    created_at: datetime = Field(default=utcnow, index=True)
    updated_at: datetime = Field(default=utcnow, index=True)


class GovernmentProject(SQLModel, table=True):
    """Canonical permanent record for government projects, MOUs, contracts, and commitments."""

    id: int | None = Field(default=None, primary_key=True)
    canonical_uid: str | None = Field(default=None, index=True, unique=True)
    slug: str = Field(index=True, unique=True)
    title: str = Field(index=True)
    aliases_json: str = Field(default="[]")
    commitment_kind: str = Field(default="infrastructure", index=True)
    sector: str = Field(default="infrastructure", index=True)
    country_code: str = Field(default="NG", index=True)
    parent_project_id: int | None = Field(default=None, foreign_key="governmentproject.id", index=True)
    institution_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    region_id: int | None = Field(default=None, foreign_key="adminregion.id", index=True)
    location_text: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    administration_label: str | None = Field(default=None, index=True)
    overseeing_official_id: int | None = Field(default=None, foreign_key="official.id", index=True)
    procurement_award_id: int | None = Field(default=None, foreign_key="procurementaward.id", index=True)
    fiscal_year: int | None = Field(default=None, index=True)
    budgeted_ngn: float = Field(default=0.0)
    disbursed_ngn: float | None = Field(default=None)
    completion_pct: int = Field(default=0)
    status: str = Field(default="announced", index=True)
    announced_on: date | None = Field(default=None, index=True)
    signed_on: date | None = Field(default=None, index=True)
    expected_completion_on: date | None = None
    original_completion_on: date | None = None
    revised_completion_on: date | None = None
    mou_expires_on: date | None = Field(default=None, index=True)
    deliverables: str | None = None
    beneficiaries: str | None = None
    financing_structure: str | None = None
    contractor_name: str | None = None
    summary: str | None = None
    image_url: str | None = None
    image_path: str | None = None
    image_caption: str | None = None
    publication_status: str = Field(default="verified", index=True)
    counts_toward_totals: bool = Field(default=True, index=True)
    source_name: str
    source_url: str | None = None
    last_verified_at: datetime | None = Field(default=None, index=True)
    last_monitored_at: datetime | None = Field(default=None, index=True)
    next_monitor_at: datetime | None = Field(default=None, index=True)
    monitor_cadence_days: int = Field(default=30)
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ProjectRelation(SQLModel, table=True):
    """Directed relationship linking parent/child projects, expansions, and MOU conversions."""

    __table_args__ = (
        UniqueConstraint("source_project_id", "target_project_id", "relation_kind", name="uq_project_relation"),
    )

    id: int | None = Field(default=None, primary_key=True)
    source_project_id: int = Field(foreign_key="governmentproject.id", index=True)
    target_project_id: int = Field(foreign_key="governmentproject.id", index=True)
    relation_kind: str = Field(index=True)
    notes: str | None = None
    source_name: str = Field(default="Public Record")
    source_url: str | None = None
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ProjectFinancialItem(SQLModel, table=True):
    """Immutable multi-currency financial revision ledger separating 9 commitment stages."""

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="governmentproject.id", index=True)
    stage_kind: str = Field(index=True)
    amount_original: float = Field(default=0.0)
    currency: str = Field(default="NGN", max_length=8, index=True)
    fx_rate_to_ngn: float | None = None
    amount_ngn_equivalent: float | None = Field(default=None, index=True)
    valuation_date: date | None = Field(default=None, index=True)
    fiscal_year: int | None = Field(default=None, index=True)
    is_current: bool = Field(default=True, index=True)
    superseded_by_id: int | None = Field(default=None, foreign_key="projectfinancialitem.id")
    verification_status: str = Field(default="official_claim", index=True)
    source_name: str
    source_url: str | None = None
    excerpt: str | None = None
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ProjectStatusEvent(SQLModel, table=True):
    """Immutable chronological lifecycle transition, milestone, and evidence log."""

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="governmentproject.id", index=True)
    event_kind: str = Field(default="status_change", index=True)
    from_status: str | None = None
    to_status: str = Field(index=True)
    title: str
    summary: str | None = None
    event_date: date | None = Field(default=None, index=True)
    published_at: datetime | None = Field(default=None, index=True)
    source_name: str
    source_url: str | None = None
    reporting_origin_key: str | None = Field(default=None, index=True)
    verification_status: str = Field(default="official_claim", index=True)
    confidence: float = Field(default=0.7)
    excerpt: str | None = None
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ProjectOfficialAttribution(SQLModel, table=True):
    """Permanent role-typed link between a project and an official, snapshotting office-at-time."""

    __table_args__ = (
        UniqueConstraint("project_id", "official_id", "role", name="uq_project_official_role"),
    )

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="governmentproject.id", index=True)
    official_id: int = Field(foreign_key="official.id", index=True)
    role: str = Field(index=True)
    office_title_at_time: str | None = None
    institution_id_at_time: int | None = Field(default=None, foreign_key="institution.id")
    administration_label: str | None = Field(default=None, index=True)
    responsibility_scope: str = Field(default="historical_participation", index=True)
    event_date: date | None = Field(default=None, index=True)
    source_name: str = Field(default="Public Record")
    source_url: str | None = None
    excerpt: str | None = None
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ProjectOrganizationRole(SQLModel, table=True):
    """Role-typed link between a project and a ministry, agency, company, DFI, or foreign partner."""

    __table_args__ = (
        UniqueConstraint("project_id", "institution_id", "role", name="uq_project_org_role"),
    )

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="governmentproject.id", index=True)
    institution_id: int = Field(foreign_key="institution.id", index=True)
    role: str = Field(index=True)
    is_binding_contract: bool = Field(default=False, index=True)
    share_pct: float | None = None
    source_name: str = Field(default="Public Record")
    source_url: str | None = None
    notes: str | None = None
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ProjectMonitoringRun(SQLModel, table=True):
    """Audit ledger of proactive project follow-up checks (including no_new_evidence outcomes)."""

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="governmentproject.id", index=True)
    search_query: str = ""
    sources_checked: int = Field(default=0)
    outcome: str = Field(default="no_new_evidence", index=True)
    findings_json: str = Field(default="{}")
    next_monitor_at: datetime | None = Field(default=None, index=True)
    ran_at: datetime = Field(default_factory=utcnow, index=True)


class ElectionResult(SQLModel, table=True):
    """Historical or current Nigerian election result linked to seats and regions."""

    id: int | None = Field(default=None, primary_key=True)
    election_year: int = Field(index=True)
    election_date: date | None = Field(default=None, index=True)
    election_kind: str = Field(default="gubernatorial", index=True)
    constituency: str = Field(index=True)
    seat_id: int | None = Field(default=None, foreign_key="officeseat.id", index=True)
    region_id: int | None = Field(default=None, foreign_key="adminregion.id", index=True)
    official_id: int | None = Field(default=None, foreign_key="official.id", index=True)
    candidate_name: str = Field(index=True)
    party_slug: str = Field(index=True)
    votes: int = Field(default=0)
    vote_share_pct: float | None = None
    is_winner: bool = Field(default=False, index=True)
    turnout_pct: float | None = None
    disputed: bool = Field(default=False, index=True)
    source_name: str
    source_url: str | None = None
    created_at: datetime = Field(default_factory=utcnow, index=True)


class LegislativeBill(SQLModel, table=True):
    """Canonical record for National and State Assembly bills and their legislative lifecycle."""

    id: int | None = Field(default=None, primary_key=True)
    canonical_uid: str | None = Field(default=None, index=True, unique=True)
    slug: str = Field(index=True, unique=True)
    bill_number: str | None = Field(default=None, index=True)
    title: str = Field(index=True)
    chamber: str = Field(default="senate", index=True)
    sponsor_official_id: int | None = Field(default=None, foreign_key="official.id", index=True)
    committee_institution_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    region_id: int | None = Field(default=None, foreign_key="adminregion.id", index=True)
    document_id: int | None = Field(default=None, foreign_key="publicdocument.id", index=True)
    stage: str = Field(default="introduced", index=True)
    introduced_on: date | None = Field(default=None, index=True)
    last_action_on: date | None = Field(default=None, index=True)
    assented_on: date | None = Field(default=None, index=True)
    sector: str = Field(default="governance", index=True)
    summary: str | None = None
    publication_status: str = Field(default="verified", index=True)
    source_name: str
    source_url: str | None = None
    created_at: datetime = Field(default=utcnow, index=True)
    updated_at: datetime = Field(default=utcnow, index=True)


class JudicialCase(SQLModel, table=True):
    """Public-interest court cases separating published judgments from ongoing/alleged proceedings."""

    id: int | None = Field(default=None, primary_key=True)
    canonical_uid: str | None = Field(default=None, index=True, unique=True)
    slug: str = Field(index=True, unique=True)
    suit_number: str | None = Field(default=None, index=True)
    title: str = Field(index=True)
    case_kind: str = Field(default="constitutional", index=True)
    court_institution_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    region_id: int | None = Field(default=None, foreign_key="adminregion.id", index=True)
    presiding_judge_id: int | None = Field(default=None, foreign_key="official.id", index=True)
    document_id: int | None = Field(default=None, foreign_key="publicdocument.id", index=True)
    parties_summary: str | None = None
    disposition_status: str = Field(default="hearing", index=True)
    filed_on: date | None = Field(default=None, index=True)
    decided_on: date | None = Field(default=None, index=True)
    is_published_judgment: bool = Field(default=False, index=True)
    summary: str | None = None
    publication_status: str = Field(default="verified", index=True)
    source_name: str
    source_url: str | None = None
    created_at: datetime = Field(default=utcnow, index=True)
    updated_at: datetime = Field(default=utcnow, index=True)


class AuditFinding(SQLModel, table=True):
    """Auditor-General, PAC, and legislative oversight findings linked to institutions and projects."""

    id: int | None = Field(default=None, primary_key=True)
    canonical_uid: str | None = Field(default=None, index=True, unique=True)
    slug: str = Field(index=True, unique=True)
    title: str = Field(index=True)
    oversight_body: str = Field(default="oaugf", index=True)
    institution_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    project_id: int | None = Field(default=None, foreign_key="governmentproject.id", index=True)
    procurement_award_id: int | None = Field(default=None, foreign_key="procurementaward.id", index=True)
    document_id: int | None = Field(default=None, foreign_key="publicdocument.id", index=True)
    fiscal_year: int | None = Field(default=None, index=True)
    amount_ngn: float | None = None
    finding_kind: str = Field(default="reported_finding", index=True)
    followup_status: str = Field(default="awaiting_followup", index=True)
    report_date: date | None = Field(default=None, index=True)
    summary: str | None = None
    publication_status: str = Field(default="verified", index=True)
    source_name: str
    source_url: str | None = None
    created_at: datetime = Field(default=utcnow, index=True)
    updated_at: datetime = Field(default=utcnow, index=True)


class RegionalIndicator(SQLModel, table=True):
    """Macro and development indicators for Nigeria (region_id=None) or specific states/LGAs."""

    __table_args__ = (
        UniqueConstraint("country_code", "region_id", "indicator_code", "year", name="uq_regional_indicator"),
    )

    id: int | None = Field(default=None, primary_key=True)
    region_id: int | None = Field(default=None, foreign_key="adminregion.id", index=True)
    country_code: str = Field(default="NG", foreign_key="country.code", index=True)
    indicator_code: str = Field(index=True)
    indicator_name: str
    domain: str = Field(default="economy", index=True)
    year: int = Field(index=True)
    value: float
    unit: str = Field(default="")
    per_capita_applicable: bool = Field(default=False)
    source_name: str
    source_url: str | None = None
    fetched_at: datetime = Field(default=utcnow, index=True)


class DiplomaticEngagement(SQLModel, table=True):
    """Bilateral and multilateral visits, summits, and agreements separating discussions from treaties."""

    id: int | None = Field(default=None, primary_key=True)
    canonical_uid: str | None = Field(default=None, index=True, unique=True)
    slug: str = Field(index=True, unique=True)
    title: str = Field(index=True)
    engagement_kind: str = Field(default="bilateral_agreement", index=True)
    partner_institution_id: int | None = Field(default=None, foreign_key="institution.id", index=True)
    partner_country_code: str | None = Field(default=None, index=True)
    lead_official_id: int | None = Field(default=None, foreign_key="official.id", index=True)
    project_id: int | None = Field(default=None, foreign_key="governmentproject.id", index=True)
    document_id: int | None = Field(default=None, foreign_key="publicdocument.id", index=True)
    engaged_on: date | None = Field(default=None, index=True)
    is_binding_agreement: bool = Field(default=False, index=True)
    summary: str | None = None
    publication_status: str = Field(default="verified", index=True)
    source_name: str
    source_url: str | None = None
    created_at: datetime = Field(default=utcnow, index=True)
    updated_at: datetime = Field(default=utcnow, index=True)


class TextEmbedding(SQLModel, table=True):
    """Optional compact BLOB vector store (adapted from tv-insights) for hybrid semantic retrieval."""

    __table_args__ = (
        UniqueConstraint("text_hash", "model", name="uq_text_embedding"),
    )

    id: int | None = Field(default=None, primary_key=True)
    text_hash: str = Field(index=True)
    model: str = Field(index=True)
    kind: str = Field(index=True)
    entity_id: int | None = Field(default=None, index=True)
    dim: int
    vector_blob: bytes
    created_at: datetime = Field(default=utcnow, index=True)
