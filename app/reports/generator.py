"""Light-themed Nigerian civic PDF intelligence brief generator using fpdf2."""
from __future__ import annotations

import json
import os
import tempfile
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from fpdf import FPDF
from sqlalchemy import desc, func
from sqlmodel import Session, select

from app.analytics.velocity import trending_officials
from app.auth.entitlements import Feature
from app.config import get_settings
from app.guardian.checks import run_all_checks
from app.models import (
    ActivityEvent,
    AdminRegion,
    BudgetAllocation,
    CuratedItem,
    CuratedItemOfficial,
    EducationRecord,
    GeneratedReport,
    GkgArticle,
    GkgArticleOfficial,
    GovernmentProject,
    Institution,
    OfficeMove,
    OfficeSeat,
    Official,
    OfficialRelation,
    PartyMembership,
    Position,
    ProcurementAward,
    utcnow,
)
from app.people.succession import seat_coverage_summary, vacant_seats
from app.people.temporal import current_clause, judicial_retirement_alerts

REPORT_CATALOG: dict[str, dict[str, str]] = {
    "nigeria-government-brief": {
        "title": "Nigeria Government Intelligence Brief",
        "cadence": "Weekly",
        "audience": "Media, Diplomatic Missions, Consulting",
        "summary": (
            "Cross-tier overview of executive activity, recent appointments, "
            "vacancies, and media coverage velocity."
        ),
    },
    "appointments-tracker": {
        "title": "Federal & State Appointments & Succession Tracker",
        "cadence": "Weekly",
        "audience": "Consulting, Government, Banks",
        "summary": (
            "Confirmed appointments, removals, acting roles, and open vacancies "
            "with source citations."
        ),
    },
    "judiciary-report": {
        "title": "Nigerian Judiciary Intelligence Report",
        "cadence": "Monthly",
        "audience": "Law Firms, NGOs, Universities",
        "summary": (
            "Superior court benches, judicial rulings/tribunals, Law School cohorts, "
            "and 2023 Fifth Alteration Act retirement watch."
        ),
    },
    "nass-party-monitor": {
        "title": "National Assembly, Legislative & Party Developments",
        "cadence": "Weekly",
        "audience": "NGOs, Media, Diplomatic Missions",
        "summary": (
            "Bills, committee hearings, and documented party-switching "
            "(cross-carpeting) timelines."
        ),
    },
    "daily-governance-brief": {
        "title": "Nigeria Daily Governance Brief",
        "cadence": "Daily",
        "audience": "Embassies, Banks, Media, Corporate Affairs",
        "summary": (
            "Daily snapshot of confirmed federal/state moves, civic alerts, "
            "judicial developments, and trending public officials."
        ),
    },
    "state-lga-monitor": {
        "title": "State & 774 LGA Governance Monitor",
        "cadence": "Weekly",
        "audience": "Development Agencies, NGOs, Researchers",
        "summary": (
            "State administration changes, 774 LGA chairmanships coverage, "
            "caretaker status, and local seat vacancies."
        ),
    },
    "regulatory-policy-monitor": {
        "title": "Regulatory, Policy & Legislative Monitor",
        "cadence": "Weekly",
        "audience": "Banks, Telecoms, Energy, Law Firms",
        "summary": (
            "Regulatory agency leadership updates, policy directives, "
            "legislative bills, and public sector probes."
        ),
    },
    "government-leadership-directory": {
        "title": "Nigeria Government Leadership Directory",
        "cadence": "Monthly",
        "audience": "Corporate Subscribers, Diplomatic Missions, Universities",
        "summary": (
            "Verified directory of incumbent federal, judicial, state, and legislative "
            "officeholders with canonical seat citations."
        ),
    },
    "procurement-budget-monitor": {
        "title": "Public Procurement, Budget & Project Intelligence",
        "cadence": "Weekly",
        "audience": "Contractors, Banks, NGOs, Development Agencies",
        "summary": (
            "Budget allocations vs. expenditure, public procurement contract awards, "
            "project delivery tracking, and stalled-disbursement alerts."
        ),
    },
}

_CADENCE_FEATURES: dict[str, Feature] = {
    "daily": Feature.PRO_REPORTS_DAILY,
    "weekly": Feature.PRO_REPORTS_WEEKLY,
    "monthly": Feature.PRO_REPORTS_MONTHLY,
}


def required_feature_for_report(report_type: str) -> Feature:
    """Return the subscription Feature entitlement required to access `report_type`."""
    if report_type not in REPORT_CATALOG:
        raise ValueError(
            f"Unsupported report_type {report_type!r}. Expected one of: {', '.join(REPORT_CATALOG)}"
        )
    cadence = REPORT_CATALOG[report_type]["cadence"].strip().lower()
    return _CADENCE_FEATURES.get(cadence, Feature.PRO_REPORTS_WEEKLY)

# Palette: Light-themed Nigerian civic palette
_EMERALD = (0, 135, 81)       # #008751 Nigerian emerald
_EMERALD_SOFT = (236, 253, 245)
_INK = (15, 23, 42)           # #0F172A Slate-900
_SLATE_600 = (71, 85, 105)    # #475569
_SLATE_500 = (100, 116, 139)  # #64748B
_SLATE_200 = (226, 232, 240)  # #E2E8F0
_SURFACE = (248, 250, 252)    # #F8FAFC
_WHITE = (255, 255, 255)
_AMBER_TEXT = (180, 83, 9)
_RED_TEXT = (185, 28, 28)

_PDF_PUNCTUATION_MAP = str.maketrans(
    {
        "\u2014": "-",     # em dash —
        "\u2013": "-",     # en dash –
        "\u2019": "'",     # right single quote ’
        "\u2018": "'",     # left single quote ‘
        "\u201c": '"',     # left double quote “
        "\u201d": '"',     # right double quote ”
        "\u2022": "*",     # bullet •
        "\u20a6": "NGN ",  # naira sign ₦
        "\u2026": "...",   # ellipsis …
        "\u00a0": " ",     # non-breaking space
    }
)


def _pdf_safe(text: str | None) -> str:
    """Normalize text to Latin-1-safe ASCII equivalents for built-in Helvetica."""
    if not text:
        return ""
    cleaned = str(text).translate(_PDF_PUNCTUATION_MAP)
    return cleaned.encode("latin-1", "replace").decode("latin-1")


def _fmt_date(value: date | datetime | None) -> str:
    if value is None:
        return "Undated"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    return value.isoformat()


def _fmt_citation(
    source_name: str | None,
    source_url: str | None = None,
    when: date | datetime | None = None,
) -> str:
    parts: list[str] = []
    if source_name:
        parts.append(f"Source: {source_name}")
    if when is not None:
        parts.append(_fmt_date(when))
    if source_url:
        parts.append(source_url)
    return _pdf_safe(" | ".join(parts)) if parts else "Source: Public record"


def _canonical_period_bounds(cadence: str, ref_now: datetime) -> tuple[date, date, str]:
    """Compute canonical inclusive (period_start, period_end, period_label) for a cadence."""
    normalized = cadence.strip().lower()
    ref_date = ref_now.date()
    if normalized == "daily":
        return ref_date, ref_date, ref_now.strftime("%Y-%m-%d")
    if normalized == "monthly":
        month_start = ref_date.replace(day=1)
        if month_start.month == 12:
            next_month = date(month_start.year + 1, 1, 1)
        else:
            next_month = date(month_start.year, month_start.month + 1, 1)
        month_end = next_month - timedelta(days=1)
        return month_start, month_end, ref_now.strftime("%B %Y")
    week_start = ref_date - timedelta(days=ref_date.weekday())
    week_end = week_start + timedelta(days=6)
    return week_start, week_end, f"Week of {week_start.isoformat()}"


def _default_period_label(cadence: str, now: datetime) -> str:
    return _canonical_period_bounds(cadence, now)[2]


def _atomic_write_bytes(target: Path, payload: bytes) -> None:
    """Write bytes atomically using a same-directory temporary file and os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.stem}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


class _BriefPDF(FPDF):
    """Custom A4 light-themed intelligence brief document."""

    def __init__(self, *, title: str, generated_at: datetime) -> None:
        super().__init__(orientation="P", unit="mm", format="A4")
        self.brief_title = _pdf_safe(title)
        self.generated_at_str = generated_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        self.set_margins(15, 14, 15)
        self.set_auto_page_break(auto=True, margin=18)
        self.alias_nb_pages()

    def header(self) -> None:
        if self.page_no() == 1:
            return
        self.set_fill_color(*_EMERALD)
        self.rect(0, 0, self.w, 2.5, style="F")
        self.set_y(6)
        self.set_font("Helvetica", style="B", size=8)
        self.set_text_color(*_EMERALD)
        self.cell(0, 4, _pdf_safe(f"GOV INSIGHTS PRO  |  {self.brief_title}"), new_x="LMARGIN", new_y="NEXT")
        self.set_draw_color(*_SLATE_200)
        self.line(self.l_margin, self.get_y() + 1, self.w - self.r_margin, self.get_y() + 1)
        self.set_y(self.get_y() + 4)

    def footer(self) -> None:
        self.set_y(-14)
        self.set_draw_color(*_SLATE_200)
        self.line(self.l_margin, self.get_y(), self.w - self.r_margin, self.get_y())
        self.set_y(-11.5)
        self.set_font("Helvetica", size=7.5)
        self.set_text_color(*_SLATE_500)
        left_text = _pdf_safe(
            f"{self.generated_at_str}  |  Source-attributed public intelligence - Gov Insights Pro"
        )
        self.cell(self.epw * 0.82, 5, left_text, align="L")
        self.cell(self.epw * 0.18, 5, f"Page {self.page_no()}/{{nb}}", align="R")

    def ensure_space(self, needed_mm: float) -> None:
        if self.get_y() + needed_mm > self.h - self.b_margin:
            self.add_page()


def _render_banner(pdf: _BriefPDF, meta: dict[str, str], period_label: str) -> None:
    pdf.set_fill_color(*_EMERALD)
    pdf.rect(0, 0, pdf.w, 34, style="F")

    pdf.set_xy(pdf.l_margin, 6.5)
    pdf.set_font("Helvetica", style="B", size=8)
    pdf.set_text_color(209, 250, 229)
    kicker = f"GOV INSIGHTS PRO  |  {meta['cadence'].upper()} INTELLIGENCE BRIEF"
    pdf.cell(pdf.epw, 4.5, _pdf_safe(kicker), new_x="LMARGIN", new_y="NEXT")

    pdf.set_x(pdf.l_margin)
    pdf.set_font("Helvetica", style="B", size=15)
    pdf.set_text_color(*_WHITE)
    pdf.multi_cell(pdf.epw, 6.5, _pdf_safe(meta["title"]), new_x="LMARGIN", new_y="NEXT")

    pdf.set_xy(pdf.l_margin, 25.5)
    pdf.set_font("Helvetica", size=8.5)
    pdf.set_text_color(236, 253, 245)
    subtitle = f"Period: {period_label}  |  Target Audience: {meta['audience']}"
    pdf.cell(pdf.epw, 4.5, _pdf_safe(subtitle), new_x="LMARGIN", new_y="NEXT")

    pdf.set_y(38.5)
    pdf.set_x(pdf.l_margin)
    pdf.set_font("Helvetica", size=9.5)
    pdf.set_text_color(*_SLATE_600)
    pdf.multi_cell(pdf.epw, 4.8, _pdf_safe(meta["summary"]), new_x="LMARGIN", new_y="NEXT")
    pdf.set_y(pdf.get_y() + 2.5)
    pdf.set_draw_color(*_SLATE_200)
    pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
    pdf.set_y(pdf.get_y() + 4)


def _render_kpis(pdf: _BriefPDF, kpis: list[tuple[str, int | str]]) -> None:
    if not kpis:
        return
    pdf.ensure_space(22)
    gap = 3.0
    count = len(kpis)
    card_w = (pdf.epw - gap * (count - 1)) / count
    top_y = pdf.get_y()
    card_h = 17.5

    for idx, (label, value) in enumerate(kpis):
        x = pdf.l_margin + idx * (card_w + gap)
        pdf.set_fill_color(*_SURFACE)
        pdf.set_draw_color(*_SLATE_200)
        pdf.rect(x, top_y, card_w, card_h, style="FD")

        # Subtle top emerald accent bar
        pdf.set_fill_color(*_EMERALD)
        pdf.rect(x, top_y, card_w, 1.4, style="F")

        pdf.set_xy(x + 2.5, top_y + 3.2)
        pdf.set_font("Helvetica", style="B", size=13)
        pdf.set_text_color(*_INK)
        pdf.cell(card_w - 5, 6.5, _pdf_safe(str(value)), new_x="LMARGIN", new_y="NEXT")

        pdf.set_xy(x + 2.5, top_y + 10.5)
        pdf.set_font("Helvetica", style="B", size=7)
        pdf.set_text_color(*_SLATE_500)
        pdf.cell(card_w - 5, 4.5, _pdf_safe(label.upper()))

    pdf.set_y(top_y + card_h + 6)


def _render_section_header(pdf: _BriefPDF, title: str, subtitle: str | None = None) -> None:
    pdf.ensure_space(16)
    y = pdf.get_y()
    pdf.set_fill_color(*_EMERALD)
    pdf.rect(pdf.l_margin, y + 0.8, 1.8, 5.2, style="F")

    pdf.set_xy(pdf.l_margin + 3.6, y)
    pdf.set_font("Helvetica", style="B", size=11.5)
    pdf.set_text_color(*_INK)
    pdf.cell(pdf.epw - 4, 6.5, _pdf_safe(title), new_x="LMARGIN", new_y="NEXT")

    if subtitle:
        pdf.set_x(pdf.l_margin + 3.6)
        pdf.set_font("Helvetica", size=8.5)
        pdf.set_text_color(*_SLATE_500)
        pdf.multi_cell(pdf.epw - 4, 4.2, _pdf_safe(subtitle), new_x="LMARGIN", new_y="NEXT")

    pdf.set_y(pdf.get_y() + 1.2)
    pdf.set_draw_color(*_SLATE_200)
    pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
    pdf.set_y(pdf.get_y() + 3)


def _render_empty(pdf: _BriefPDF, message: str) -> None:
    pdf.ensure_space(10)
    pdf.set_x(pdf.l_margin)
    pdf.set_font("Helvetica", style="I", size=9)
    pdf.set_text_color(*_SLATE_500)
    pdf.multi_cell(pdf.epw, 5, _pdf_safe(message), new_x="LMARGIN", new_y="NEXT")
    pdf.set_y(pdf.get_y() + 3)


def _render_item_block(
    pdf: _BriefPDF,
    *,
    heading: str,
    meta: str | None = None,
    body: str | None = None,
    citation: str | None = None,
    status_color: tuple[int, int, int] = _EMERALD,
) -> None:
    pdf.ensure_space(18)
    pdf.set_x(pdf.l_margin)
    pdf.set_font("Helvetica", style="B", size=9.5)
    pdf.set_text_color(*_INK)
    pdf.multi_cell(pdf.epw, 4.6, _pdf_safe(heading), new_x="LMARGIN", new_y="NEXT")

    if meta:
        pdf.set_x(pdf.l_margin)
        pdf.set_font("Helvetica", style="B", size=8)
        pdf.set_text_color(*status_color)
        pdf.multi_cell(pdf.epw, 4.0, _pdf_safe(meta), new_x="LMARGIN", new_y="NEXT")

    if body:
        pdf.set_x(pdf.l_margin)
        pdf.set_font("Helvetica", size=8.5)
        pdf.set_text_color(*_SLATE_600)
        pdf.multi_cell(pdf.epw, 4.2, _pdf_safe(body[:420]), new_x="LMARGIN", new_y="NEXT")

    if citation:
        pdf.set_x(pdf.l_margin)
        pdf.set_font("Helvetica", size=7.5)
        pdf.set_text_color(*_SLATE_500)
        pdf.multi_cell(pdf.epw, 3.8, _pdf_safe(citation), wrapmode="CHAR", new_x="LMARGIN", new_y="NEXT")

    pdf.set_y(pdf.get_y() + 1.5)
    pdf.set_draw_color(*_SLATE_200)
    pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
    pdf.set_y(pdf.get_y() + 2.2)


def _render_table(
    pdf: _BriefPDF,
    headers: list[str],
    rows: list[list[str]],
    col_ratios: list[float],
) -> None:
    if not rows:
        return
    widths = [pdf.epw * r for r in col_ratios]

    def _draw_header() -> None:
        pdf.set_fill_color(*_EMERALD_SOFT)
        pdf.set_draw_color(*_SLATE_200)
        pdf.set_text_color(*_INK)
        pdf.set_font("Helvetica", style="B", size=8)
        pdf.set_x(pdf.l_margin)
        for header, w in zip(headers, widths, strict=True):
            pdf.cell(w, 6.5, _pdf_safe(header), border=1, fill=True, align="L")
        pdf.ln()

    pdf.ensure_space(14)
    _draw_header()

    pdf.set_font("Helvetica", size=8)
    pdf.set_text_color(*_INK)
    pdf.set_draw_color(*_SLATE_200)
    for idx, row in enumerate(rows):
        if pdf.get_y() + 7 > pdf.h - pdf.b_margin:
            pdf.add_page()
            _draw_header()
            pdf.set_font("Helvetica", size=8)
            pdf.set_text_color(*_INK)
            pdf.set_draw_color(*_SLATE_200)

        fill = idx % 2 == 1
        pdf.set_fill_color(*(_SURFACE if fill else _WHITE))
        pdf.set_x(pdf.l_margin)
        for val, w in zip(row, widths, strict=True):
            max_chars = max(8, int(w * 0.52))
            cell_txt = _pdf_safe(val)
            if len(cell_txt) > max_chars:
                cell_txt = cell_txt[: max_chars - 3] + "..."
            pdf.cell(w, 6.0, cell_txt, border=1, fill=True, align="L")
        pdf.ln()
    pdf.set_y(pdf.get_y() + 4)


def _verified_official_clause() -> Any:
    return sa.and_(
        Official.publication_status == "verified",
        Official.active == True,  # noqa: E712
    )


def _date_or_dt_clauses(
    date_col: Any,
    dt_col: Any,
    period_start: date | None,
    period_end: date | None,
) -> list[Any]:
    """Filter rows where `date_col` (or fallback `dt_col`) falls within [period_start, period_end]."""
    clauses: list[Any] = []
    if period_start is not None:
        start_dt = datetime(period_start.year, period_start.month, period_start.day, tzinfo=timezone.utc)
        clauses.append(
            sa.or_(
                sa.and_(date_col.is_not(None), date_col >= period_start),
                sa.and_(date_col.is_(None), dt_col >= start_dt),
            )
        )
    if period_end is not None:
        end_excl_dt = (
            datetime(period_end.year, period_end.month, period_end.day, tzinfo=timezone.utc)
            + timedelta(days=1)
        )
        clauses.append(
            sa.or_(
                sa.and_(date_col.is_not(None), date_col <= period_end),
                sa.and_(date_col.is_(None), dt_col < end_excl_dt),
            )
        )
    return clauses


def _dt_or_dt_clauses(
    primary_dt_col: Any,
    fallback_dt_col: Any,
    period_start: date | None,
    period_end: date | None,
) -> list[Any]:
    """Filter rows where `primary_dt_col` (or fallback `fallback_dt_col`) falls within [period_start, period_end]."""
    clauses: list[Any] = []
    if period_start is not None:
        start_dt = datetime(period_start.year, period_start.month, period_start.day, tzinfo=timezone.utc)
        clauses.append(
            sa.or_(
                sa.and_(primary_dt_col.is_not(None), primary_dt_col >= start_dt),
                sa.and_(primary_dt_col.is_(None), fallback_dt_col >= start_dt),
            )
        )
    if period_end is not None:
        end_excl_dt = (
            datetime(period_end.year, period_end.month, period_end.day, tzinfo=timezone.utc)
            + timedelta(days=1)
        )
        clauses.append(
            sa.or_(
                sa.and_(primary_dt_col.is_not(None), primary_dt_col < end_excl_dt),
                sa.and_(primary_dt_col.is_(None), fallback_dt_col < end_excl_dt),
            )
        )
    return clauses


def _period_trending_officials(
    session: Session,
    *,
    period_start: date | None,
    period_end: date | None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Compute trending verified officials within [period_start, period_end] or default 7-day window."""
    if period_start is None and period_end is None:
        return trending_officials(session, days=7, limit=limit)

    verified_officials = {
        o.id: o
        for o in session.exec(select(Official).where(_verified_official_clause()))
        if o.id is not None
    }
    if not verified_officials:
        return []

    mentions_period: dict[int, int] = defaultdict(int)
    sentiment_scores: dict[int, list[float]] = defaultdict(list)

    curated_rows = session.exec(
        select(CuratedItemOfficial.official_id, CuratedItem.sentiment_score)
        .join(CuratedItem, CuratedItemOfficial.item_id == CuratedItem.id)
        .where(*_dt_or_dt_clauses(CuratedItem.published_at, CuratedItem.fetched_at, period_start, period_end))
    )
    for official_id, score in curated_rows:
        if official_id not in verified_officials:
            continue
        mentions_period[official_id] += 1
        sentiment_scores[official_id].append(float(score or 0.0))

    gkg_rows = session.exec(
        select(GkgArticleOfficial.official_id, GkgArticle.tone)
        .join(GkgArticle, GkgArticleOfficial.article_id == GkgArticle.id)
        .where(*_dt_or_dt_clauses(GkgArticle.published_at, GkgArticle.fetched_at, period_start, period_end))
    )
    for official_id, tone in gkg_rows:
        if official_id not in verified_officials:
            continue
        mentions_period[official_id] += 1
        sentiment_scores[official_id].append(max(-1.0, min(1.0, float(tone or 0.0) / 10.0)))

    results: list[dict[str, Any]] = []
    for official_id, count_val in mentions_period.items():
        if count_val <= 0:
            continue
        official = verified_officials[official_id]
        scores = sentiment_scores.get(official_id) or []
        avg_sentiment = round(sum(scores) / len(scores), 4) if scores else 0.0
        label = "positive" if avg_sentiment >= 0.05 else ("negative" if avg_sentiment <= -0.05 else "neutral")
        results.append(
            {
                "official": official.model_dump(mode="json"),
                "mentions_7d": count_val,
                "mentions_24h": 0,
                "avg_sentiment": avg_sentiment,
                "label": label,
            }
        )

    results.sort(key=lambda row: (row["mentions_7d"], row["avg_sentiment"]), reverse=True)
    return results[:limit]


def _officials_map(session: Session, ids: set[int]) -> dict[int, Official]:
    if not ids:
        return {}
    return {
        o.id: o
        for o in session.exec(
            select(Official).where(Official.id.in_(list(ids)), _verified_official_clause())
        )
        if o.id is not None
    }


def _institutions_map(session: Session, ids: set[int]) -> dict[int, Institution]:
    if not ids:
        return {}
    return {
        i.id: i
        for i in session.exec(select(Institution).where(Institution.id.in_(list(ids))))
        if i.id is not None
    }


def _render_vacancies_section(pdf: _BriefPDF, vacancies: list[dict[str, Any]], *, limit: int = 12) -> None:
    _render_section_header(
        pdf,
        "Open Constitutional & Institutional Vacancies",
        "Tracked canonical seats with prior holders and no verified current officeholder.",
    )
    if not vacancies:
        _render_empty(pdf, "No open vacancies detected across tracked canonical seats.")
        return

    rows: list[list[str]] = []
    for v in vacancies[:limit]:
        inst = v.get("institution")
        last_off = v.get("last_holder")
        rows.append(
            [
                str(v.get("title") or v.get("seat_slug") or "-"),
                inst.name if inst else "-",
                last_off.name if last_off else "-",
                _fmt_date(v.get("vacated_on")),
            ]
        )
    _render_table(
        pdf,
        ["Seat / Office", "Institution", "Last Holder", "Vacated On"],
        rows,
        [0.32, 0.30, 0.24, 0.14],
    )


def _render_moves_list(
    pdf: _BriefPDF,
    moves: list[OfficeMove],
    officials: dict[int, Official],
    institutions: dict[int, Institution],
    *,
    empty_message: str,
) -> None:
    if not moves:
        _render_empty(pdf, empty_message)
        return

    for mv in moves:
        off = officials.get(mv.official_id)
        inst = institutions.get(mv.to_institution_id) if mv.to_institution_id else None
        off_name = off.name if off else f"Official #{mv.official_id}"
        role = mv.to_title or mv.move_kind.replace("_", " ").title()
        if mv.to_is_acting and "acting" not in role.lower():
            role = f"Acting {role}"
        inst_part = f" at {inst.name}" if inst else ""
        heading = f"{off_name} - {role}{inst_part}"
        meta = (
            f"Kind: {mv.move_kind.replace('_', ' ').title()}  |  "
            f"Status: {mv.status.upper()}  |  Effective: {_fmt_date(mv.effective_on)}"
        )
        status_color = _EMERALD if mv.status == "approved" else (_AMBER_TEXT if mv.status == "pending" else _RED_TEXT)
        _render_item_block(
            pdf,
            heading=heading,
            meta=meta,
            body=mv.source_excerpt,
            citation=_fmt_citation(mv.source_name, mv.source_url, mv.effective_on),
            status_color=status_color,
        )


def _build_nigeria_government_brief(
    session: Session,
    pdf: _BriefPDF,
    *,
    period_start: date | None = None,
    period_end: date | None = None,
) -> dict[str, Any]:
    officials_count = session.exec(
        select(func.count(Official.id)).where(_verified_official_clause())
    ).one()
    positions_count = session.exec(
        select(func.count(Position.id))
        .join(Official, Position.official_id == Official.id)
        .where(current_clause(), _verified_official_clause())
    ).one()
    institutions_count = session.exec(
        select(func.count(Institution.id)).where(Institution.active == True)  # noqa: E712
    ).one()
    curated_count = session.exec(
        select(func.count(CuratedItem.id)).where(
            *_dt_or_dt_clauses(CuratedItem.published_at, CuratedItem.fetched_at, period_start, period_end)
        )
    ).one()
    gkg_count = session.exec(
        select(func.count(GkgArticle.id)).where(
            *_dt_or_dt_clauses(GkgArticle.published_at, GkgArticle.fetched_at, period_start, period_end)
        )
    ).one()

    trending = _period_trending_officials(
        session, period_start=period_start, period_end=period_end, limit=10
    )
    moves = list(
        session.exec(
            select(OfficeMove)
            .join(Official, OfficeMove.official_id == Official.id)
            .where(
                _verified_official_clause(),
                *_date_or_dt_clauses(OfficeMove.effective_on, OfficeMove.created_at, period_start, period_end),
            )
            .order_by(desc(OfficeMove.effective_on), desc(OfficeMove.created_at))
            .limit(10)
        )
    )
    vacancies = vacant_seats(session)
    guardian = run_all_checks(session)

    _render_kpis(
        pdf,
        [
            ("Verified Officials", officials_count),
            ("Current Positions", positions_count),
            ("Active Institutions", institutions_count),
            ("Open Vacancies", len(vacancies)),
        ],
    )

    # 1. Media Coverage Velocity
    velocity_title = (
        "Media Coverage Velocity (7-Day Window)"
        if period_start is None and period_end is None
        else "Media Coverage Velocity (Period Window)"
    )
    _render_section_header(
        pdf,
        velocity_title,
        f"Aggregated across {curated_count} curated news items and {gkg_count} GDELT GKG records.",
    )
    if trending:
        t_rows = []
        for row in trending:
            off_dict = row.get("official") or {}
            t_rows.append(
                [
                    str(off_dict.get("name") or "-"),
                    str(off_dict.get("party_slug") or "-").upper(),
                    str(row.get("mentions_7d", 0)),
                    str(row.get("mentions_24h", 0)),
                    f"{row.get('avg_sentiment', 0.0):+.2f} ({row.get('label', 'neutral')})",
                ]
            )
        _render_table(
            pdf,
            ["Official", "Party", "Mentions" if (period_start or period_end) else "7d Mentions", "24h", "Avg Tone"],
            t_rows,
            [0.36, 0.14, 0.14, 0.10, 0.26],
        )
    else:
        _render_empty(pdf, "No official media mentions recorded in the selected window.")

    # 2. Recent Office Moves
    _render_section_header(
        pdf,
        "Recent Executive & Public Office Moves",
        "Latest confirmed and pending appointments, confirmations, removals, and transfers.",
    )
    off_ids = {m.official_id for m in moves}
    inst_ids = {m.to_institution_id for m in moves if m.to_institution_id is not None}
    _render_moves_list(
        pdf,
        moves,
        _officials_map(session, off_ids),
        _institutions_map(session, inst_ids),
        empty_message="No recent office moves logged.",
    )

    # 3. Vacancies
    _render_vacancies_section(pdf, vacancies, limit=10)

    # 4. Guardian Integrity Checks
    checks = guardian.get("checks") or []
    _render_section_header(
        pdf,
        f"Data Integrity & Guardian Status ({str(guardian.get('overall', 'unknown')).upper()})",
        "Automated provenance, temporal purity, and coverage verification checks.",
    )
    if checks:
        g_rows = [
            [
                str(c.get("id", "")).replace("_", " ").title(),
                str(c.get("status", "")).upper(),
                str(c.get("detail", "")),
            ]
            for c in checks
        ]
        _render_table(pdf, ["Check", "Status", "Detail"], g_rows, [0.34, 0.12, 0.54])
    else:
        _render_empty(pdf, "No guardian checks available.")

    return {
        "verified_officials": officials_count,
        "current_positions": positions_count,
        "active_institutions": institutions_count,
        "curated_items_count": curated_count,
        "open_vacancies": len(vacancies),
        "trending_count": len(trending),
        "recent_moves_count": len(moves),
        "guardian_overall": guardian.get("overall"),
    }


def _build_appointments_tracker(
    session: Session,
    pdf: _BriefPDF,
    *,
    period_start: date | None = None,
    period_end: date | None = None,
) -> dict[str, Any]:
    move_period_clauses = _date_or_dt_clauses(
        OfficeMove.effective_on, OfficeMove.created_at, period_start, period_end
    )
    approved_moves = list(
        session.exec(
            select(OfficeMove)
            .join(Official, OfficeMove.official_id == Official.id)
            .where(
                _verified_official_clause(),
                OfficeMove.status == "approved",
                *move_period_clauses,
            )
            .order_by(desc(OfficeMove.effective_on), desc(OfficeMove.created_at))
            .limit(15)
        )
    )
    pending_moves = list(
        session.exec(
            select(OfficeMove)
            .join(Official, OfficeMove.official_id == Official.id)
            .where(
                _verified_official_clause(),
                OfficeMove.status == "pending",
                *move_period_clauses,
            )
            .order_by(desc(OfficeMove.effective_on), desc(OfficeMove.created_at))
            .limit(15)
        )
    )
    acting_positions = list(
        session.exec(
            select(Position)
            .join(Official, Position.official_id == Official.id)
            .where(_verified_official_clause(), current_clause(), Position.is_acting == True)  # noqa: E712
            .order_by(desc(Position.started_on), Position.title)
        )
    )
    vacancies = vacant_seats(session)

    _render_kpis(
        pdf,
        [
            ("Approved Moves", len(approved_moves)),
            ("Pending Moves", len(pending_moves)),
            ("Acting Roles", len(acting_positions)),
            ("Open Vacancies", len(vacancies)),
        ],
    )

    off_ids = {m.official_id for m in approved_moves + pending_moves} | {p.official_id for p in acting_positions}
    inst_ids = {m.to_institution_id for m in approved_moves + pending_moves if m.to_institution_id is not None} | {
        p.institution_id for p in acting_positions
    }
    officials = _officials_map(session, off_ids)
    institutions = _institutions_map(session, inst_ids)

    _render_section_header(
        pdf,
        "Confirmed & Approved Appointments / Removals",
        "Verified transitions incorporated into canonical officeholding records.",
    )
    _render_moves_list(
        pdf,
        approved_moves,
        officials,
        institutions,
        empty_message="No approved appointments or removals recorded.",
    )

    _render_section_header(
        pdf,
        "Pending Verification Moves",
        "Reported nominations, appointments, or departures awaiting editorial sign-off.",
    )
    _render_moves_list(
        pdf,
        pending_moves,
        officials,
        institutions,
        empty_message="No pending moves in the review queue.",
    )

    _render_section_header(
        pdf,
        "Current Acting Roles",
        "Verified current positions held in an acting or interim capacity.",
    )
    if acting_positions:
        for pos in acting_positions:
            off = officials.get(pos.official_id)
            inst = institutions.get(pos.institution_id)
            heading = f"{off.name if off else f'Official #{pos.official_id}'} - {pos.title}"
            if inst:
                heading += f" ({inst.name})"
            meta = f"Branch: {pos.branch.title()}  |  Mandate: {pos.mandate_kind.title()}  |  Started: {_fmt_date(pos.started_on)}"
            _render_item_block(
                pdf,
                heading=heading,
                meta=meta,
                citation=_fmt_citation(pos.source_name, pos.source_url, pos.started_on),
                status_color=_AMBER_TEXT,
            )
    else:
        _render_empty(pdf, "No verified current acting roles recorded.")

    _render_vacancies_section(pdf, vacancies, limit=15)

    return {
        "approved_moves": len(approved_moves),
        "pending_moves": len(pending_moves),
        "acting_roles": len(acting_positions),
        "open_vacancies": len(vacancies),
    }


def _build_judiciary_report(
    session: Session,
    pdf: _BriefPDF,
    *,
    period_start: date | None = None,
    period_end: date | None = None,
) -> dict[str, Any]:
    courts = list(
        session.exec(
            select(Institution)
            .where(Institution.kind == "judiciary")
            .order_by(Institution.name)
        )
    )
    court_map = {c.id: c for c in courts if c.id is not None}

    judge_positions: list[Position] = []
    if court_map:
        judge_positions = list(
            session.exec(
                select(Position)
                .join(Official, Position.official_id == Official.id)
                .where(
                    _verified_official_clause(),
                    Position.institution_id.in_(list(court_map)),
                    current_clause(),
                )
                .order_by(Position.institution_id, Position.title)
            )
        )

    raw_alerts = judicial_retirement_alerts(session)
    alert_off_ids = {a["official_id"] for a in raw_alerts if a.get("official_id") is not None}
    verified_alert_officials = _officials_map(session, alert_off_ids)
    alerts = [a for a in raw_alerts if a.get("official_id") in verified_alert_officials]

    events = list(
        session.exec(
            select(ActivityEvent)
            .join(Official, ActivityEvent.official_id == Official.id)
            .where(
                _verified_official_clause(),
                ActivityEvent.kind.in_(["ruling", "tribunal"]),
                *_date_or_dt_clauses(ActivityEvent.event_date, ActivityEvent.created_at, period_start, period_end),
            )
            .order_by(desc(ActivityEvent.event_date), desc(ActivityEvent.created_at))
            .limit(15)
        )
    )

    judge_ids = {p.official_id for p in judge_positions}
    event_off_ids = {e.official_id for e in events}
    all_off_ids = judge_ids | event_off_ids
    officials = _officials_map(session, all_off_ids)

    event_inst_ids = {e.institution_id for e in events if e.institution_id is not None}
    extra_insts = _institutions_map(session, event_inst_ids - set(court_map))
    all_insts = {**court_map, **extra_insts}

    _render_kpis(
        pdf,
        [
            ("Superior Courts", len(courts)),
            ("Current Judges", len(judge_positions)),
            ("Retirement Alerts", len(alerts)),
            ("Rulings & Tribunals", len(events)),
        ],
    )

    # 1. Superior Court Benches
    _render_section_header(
        pdf,
        "Superior Court Benches",
        "Tracked judicial institutions and verified active bench headcount.",
    )
    bench_counts: dict[int, int] = defaultdict(int)
    for pos in judge_positions:
        bench_counts[pos.institution_id] += 1

    if courts:
        court_rows = [
            [
                c.name,
                str(bench_counts.get(c.id or 0, 0)),
                c.website or "-",
            ]
            for c in courts
        ]
        _render_table(pdf, ["Court / Judicial Body", "Current Judges", "Official Reference"], court_rows, [0.52, 0.16, 0.32])
    else:
        _render_empty(pdf, "No judiciary institutions currently registered.")

    # 2. Current Judges Roster & Law School Cohort Context
    _render_section_header(
        pdf,
        "Verified Current Judges & Law School Cohorts",
        "Active judicial officeholders with bar call year and Law School cohort records where verified.",
    )
    law_school_cohorts: dict[int, list[str]] = defaultdict(list)
    if judge_ids:
        edu_rows = list(
            session.exec(
                select(EducationRecord, Institution)
                .join(Institution, EducationRecord.institution_id == Institution.id)
                .where(
                    EducationRecord.official_id.in_(list(judge_ids)),
                    Institution.kind == "law_school",
                )
            )
        )
        for edu, edu_inst in edu_rows:
            yr = f" ({edu.end_year or edu.start_year})" if (edu.end_year or edu.start_year) else ""
            law_school_cohorts[edu.official_id].append(f"{edu_inst.name}{yr}")

        rel_rows = list(
            session.exec(
                select(OfficialRelation).where(
                    OfficialRelation.relation == "same_law_school_cohort",
                    OfficialRelation.status == "shown",
                )
            )
        )
        candidate_links = [
            r for r in rel_rows if r.official_a_id in judge_ids or r.official_b_id in judge_ids
        ]
        peer_ids = {r.official_a_id for r in candidate_links} | {r.official_b_id for r in candidate_links}
        verified_peers = _officials_map(session, peer_ids)
        cohort_links = [
            r
            for r in candidate_links
            if r.official_a_id in verified_peers and r.official_b_id in verified_peers
        ]
    else:
        cohort_links = []

    if judge_positions:
        for pos in judge_positions[:20]:
            off = officials.get(pos.official_id)
            court = court_map.get(pos.institution_id)
            off_name = off.name if off else f"Official #{pos.official_id}"
            bar_part = f"Bar Call: {off.bar_call_year}" if (off and off.bar_call_year) else "Bar Call: Unrecorded"
            cohort_txt = (
                f"  |  Law School: {', '.join(law_school_cohorts[pos.official_id])}"
                if pos.official_id in law_school_cohorts
                else ""
            )
            _render_item_block(
                pdf,
                heading=f"{off_name} - {pos.title} ({court.name if court else 'Court'})",
                meta=f"Started: {_fmt_date(pos.started_on)}  |  {bar_part}{cohort_txt}",
                citation=_fmt_citation(pos.source_name, pos.source_url, pos.started_on),
            )
        if cohort_links:
            pdf.set_x(pdf.l_margin)
            pdf.set_font("Helvetica", size=8.5)
            pdf.set_text_color(*_SLATE_600)
            pdf.multi_cell(
                pdf.epw,
                4.5,
                _pdf_safe(
                    f"Cross-bench Law School cohort edges verified on record: {len(cohort_links)} documented peer connection(s)."
                ),
                new_x="LMARGIN",
                new_y="NEXT",
            )
            pdf.set_y(pdf.get_y() + 2.5)
    else:
        _render_empty(pdf, "No verified current judicial positions recorded.")

    # 3. 2023 Fifth Alteration Act Retirement Watch
    _render_section_header(
        pdf,
        "2023 Fifth Alteration Act Statutory Retirement Watch (Age 70)",
        "Judges on current or unconfirmed benches at or above the harmonized 70-year retirement age.",
    )
    if alerts:
        alert_rows = [
            [
                str(a.get("official_name") or "-"),
                str(a.get("institution_name") or "-"),
                str(a.get("title") or "-"),
                f"{a.get('age')} / {a.get('statutory_limit')}",
                str(a.get("temporal_status") or "").upper(),
            ]
            for a in alerts
        ]
        _render_table(
            pdf,
            ["Judge", "Court", "Title", "Age / Limit", "Status"],
            alert_rows,
            [0.24, 0.28, 0.24, 0.12, 0.12],
        )
    else:
        _render_empty(pdf, "No judicial officeholders flagged at or above the 70-year statutory retirement age.")

    # 4. Judicial Rulings & Tribunals
    _render_section_header(
        pdf,
        "Recent Judicial Rulings & Tribunal Proceedings",
        "Structured court rulings and election/statutory tribunal activities with source citations.",
    )
    if events:
        for ev in events:
            off = officials.get(ev.official_id)
            inst = all_insts.get(ev.institution_id) if ev.institution_id else None
            heading = ev.title
            context_parts = [ev.kind.upper(), ev.status.upper(), _fmt_date(ev.event_date)]
            if off:
                context_parts.append(off.name)
            if inst:
                context_parts.append(inst.name)
            _render_item_block(
                pdf,
                heading=heading,
                meta="  |  ".join(context_parts),
                body=ev.summary,
                citation=_fmt_citation(ev.source_name, ev.source_url, ev.event_date),
            )
    else:
        _render_empty(pdf, "No judicial rulings or tribunal events recorded.")

    return {
        "superior_courts": len(courts),
        "current_judges": len(judge_positions),
        "retirement_alerts": len(alerts),
        "rulings_and_tribunals": len(events),
    }


def _build_nass_party_monitor(
    session: Session,
    pdf: _BriefPDF,
    *,
    period_start: date | None = None,
    period_end: date | None = None,
) -> dict[str, Any]:
    events = list(
        session.exec(
            select(ActivityEvent)
            .join(Official, ActivityEvent.official_id == Official.id)
            .where(
                _verified_official_clause(),
                ActivityEvent.kind.in_(["bill", "hearing"]),
                *_date_or_dt_clauses(ActivityEvent.event_date, ActivityEvent.created_at, period_start, period_end),
            )
            .order_by(desc(ActivityEvent.event_date), desc(ActivityEvent.created_at))
            .limit(15)
        )
    )
    memberships = list(
        session.exec(
            select(PartyMembership)
            .join(Official, PartyMembership.official_id == Official.id)
            .where(
                _verified_official_clause(),
                *_date_or_dt_clauses(PartyMembership.started_on, PartyMembership.created_at, period_start, period_end),
            )
            .order_by(desc(PartyMembership.started_on), desc(PartyMembership.created_at))
        )
    )

    leg_inst_ids = {
        i.id
        for i in session.exec(select(Institution).where(Institution.kind.in_(["legislature", "committee"])))
        if i.id is not None
    }
    leg_pos_ids = {
        p.id
        for p in session.exec(select(Position).where(Position.branch == "legislative"))
        if p.id is not None
    }
    all_moves = list(
        session.exec(
            select(OfficeMove)
            .join(Official, OfficeMove.official_id == Official.id)
            .where(
                _verified_official_clause(),
                *_date_or_dt_clauses(OfficeMove.effective_on, OfficeMove.created_at, period_start, period_end),
            )
            .order_by(desc(OfficeMove.effective_on), desc(OfficeMove.created_at))
        )
    )
    leg_moves = [
        mv
        for mv in all_moves
        if mv.to_branch == "legislative"
        or (mv.to_institution_id is not None and mv.to_institution_id in leg_inst_ids)
        or (mv.from_position_id is not None and mv.from_position_id in leg_pos_ids)
    ][:15]

    by_official_party: dict[int, list[PartyMembership]] = defaultdict(list)
    for pm in memberships:
        by_official_party[pm.official_id].append(pm)
    switchers = {oid: rows for oid, rows in by_official_party.items() if len(rows) >= 2}

    off_ids = (
        {e.official_id for e in events}
        | {pm.official_id for pm in memberships}
        | {mv.official_id for mv in leg_moves}
    )
    inst_ids = (
        {e.institution_id for e in events if e.institution_id is not None}
        | {pm.party_institution_id for pm in memberships if pm.party_institution_id is not None}
        | {mv.to_institution_id for mv in leg_moves if mv.to_institution_id is not None}
    )
    officials = _officials_map(session, off_ids)
    institutions = _institutions_map(session, inst_ids)

    _render_kpis(
        pdf,
        [
            ("Bills & Hearings", len(events)),
            ("Party Records", len(memberships)),
            ("Cross-Carpeting", len(switchers)),
            ("Legislative Moves", len(leg_moves)),
        ],
    )

    # 1. Bills & Committee Hearings
    _render_section_header(
        pdf,
        "National Assembly Bills & Committee Hearings",
        "Legislative activity across Senate, House of Representatives, and standing committees.",
    )
    if events:
        for ev in events:
            off = officials.get(ev.official_id)
            inst = institutions.get(ev.institution_id) if ev.institution_id else None
            parts = [ev.kind.upper(), ev.status.upper(), _fmt_date(ev.event_date)]
            if off:
                parts.append(off.name)
            if inst:
                parts.append(inst.name)
            _render_item_block(
                pdf,
                heading=ev.title,
                meta="  |  ".join(parts),
                body=ev.summary,
                citation=_fmt_citation(ev.source_name, ev.source_url, ev.event_date),
            )
    else:
        _render_empty(pdf, "No legislative bills or committee hearings recorded.")

    # 2. Party-Switching (Cross-Carpeting) Timelines
    _render_section_header(
        pdf,
        "Documented Party-Switching (Cross-Carpeting) & Affiliations",
        "Dated political party affiliation timelines and inter-party defections.",
    )
    if switchers:
        for oid, rows in sorted(switchers.items(), key=lambda item: len(item[1]), reverse=True)[:10]:
            off = officials.get(oid)
            ordered = sorted(rows, key=lambda r: (r.started_on or date.min, r.id or 0))
            chain = " -> ".join(
                f"{r.party_slug.upper()} ({_fmt_date(r.started_on)}"
                f"{' to ' + _fmt_date(r.ended_on) if r.ended_on else ' - present'})"
                for r in ordered
            )
            latest = ordered[-1]
            _render_item_block(
                pdf,
                heading=f"{off.name if off else f'Official #{oid}'} ({len(ordered)} documented affiliations)",
                meta=chain,
                body=latest.note,
                citation=_fmt_citation(latest.source_name, latest.source_url, latest.started_on),
                status_color=_AMBER_TEXT,
            )
    elif memberships:
        for pm in memberships[:12]:
            off = officials.get(pm.official_id)
            p_inst = institutions.get(pm.party_institution_id) if pm.party_institution_id else None
            party_label = p_inst.name if p_inst else pm.party_slug.upper()
            span = f"{_fmt_date(pm.started_on)} to {_fmt_date(pm.ended_on) if pm.ended_on else 'Present'}"
            _render_item_block(
                pdf,
                heading=f"{off.name if off else f'Official #{pm.official_id}'} - {party_label}",
                meta=f"Affiliation Span: {span}",
                body=pm.note,
                citation=_fmt_citation(pm.source_name, pm.source_url, pm.started_on),
            )
    else:
        _render_empty(pdf, "No party membership or cross-carpeting records found.")

    # 3. Recent Legislative Moves
    _render_section_header(
        pdf,
        "Recent Legislative Office Moves",
        "Elections, committee leadership assignments, suspensions, and chamber transitions.",
    )
    _render_moves_list(
        pdf,
        leg_moves,
        officials,
        institutions,
        empty_message="No legislative office moves recorded.",
    )

    return {
        "bills_and_hearings": len(events),
        "party_memberships": len(memberships),
        "cross_carpeting_officials": len(switchers),
        "legislative_moves": len(leg_moves),
    }


def _render_coverage_disclosure(
    pdf: _BriefPDF,
    *,
    period_start: date | None,
    period_end: date | None,
    notes: list[str],
) -> None:
    """Render a consistent methodology and coverage limitations block."""
    window_desc = (
        f"{period_start.isoformat()} to {period_end.isoformat()}"
        if period_start and period_end
        else (
            f"from {period_start.isoformat()}"
            if period_start
            else (f"through {period_end.isoformat()}" if period_end else "all recorded dates")
        )
    )
    _render_section_header(
        pdf,
        "Data Coverage & Methodology Disclosure",
        f"Reporting window: {window_desc}. Only verified active official records are included.",
    )
    for note in notes:
        pdf.ensure_space(8)
        pdf.set_x(pdf.l_margin)
        pdf.set_font("Helvetica", size=8.5)
        pdf.set_text_color(*_SLATE_600)
        pdf.multi_cell(pdf.epw, 4.2, _pdf_safe(f"* {note}"), new_x="LMARGIN", new_y="NEXT")
    pdf.set_y(pdf.get_y() + 2.5)


def _render_activity_events(
    pdf: _BriefPDF,
    events: list[ActivityEvent],
    officials: dict[int, Official],
    institutions: dict[int, Institution],
    *,
    empty_message: str,
) -> None:
    if not events:
        _render_empty(pdf, empty_message)
        return
    for ev in events:
        off = officials.get(ev.official_id)
        inst = institutions.get(ev.institution_id) if ev.institution_id else None
        parts = [ev.kind.upper(), ev.status.upper(), _fmt_date(ev.event_date)]
        if off:
            parts.append(off.name)
        if inst:
            parts.append(inst.name)
        _render_item_block(
            pdf,
            heading=ev.title,
            meta="  |  ".join(parts),
            body=ev.summary,
            citation=_fmt_citation(ev.source_name, ev.source_url, ev.event_date),
        )


def _build_daily_governance_brief(
    session: Session,
    pdf: _BriefPDF,
    *,
    period_start: date | None = None,
    period_end: date | None = None,
) -> dict[str, Any]:
    move_clauses = _date_or_dt_clauses(
        OfficeMove.effective_on, OfficeMove.created_at, period_start, period_end
    )
    confirmed_moves = list(
        session.exec(
            select(OfficeMove)
            .join(Official, OfficeMove.official_id == Official.id)
            .where(
                _verified_official_clause(),
                OfficeMove.status == "approved",
                *move_clauses,
            )
            .order_by(desc(OfficeMove.effective_on), desc(OfficeMove.created_at))
            .limit(12)
        )
    )

    curated_clauses = _dt_or_dt_clauses(
        CuratedItem.published_at, CuratedItem.fetched_at, period_start, period_end
    )
    curated_count = session.exec(select(func.count(CuratedItem.id)).where(*curated_clauses)).one()
    curated_items = list(
        session.exec(
            select(CuratedItem)
            .where(*curated_clauses)
            .order_by(desc(CuratedItem.published_at), desc(CuratedItem.fetched_at))
            .limit(10)
        )
    )
    gkg_count = session.exec(
        select(func.count(GkgArticle.id)).where(
            *_dt_or_dt_clauses(GkgArticle.published_at, GkgArticle.fetched_at, period_start, period_end)
        )
    ).one()

    events = list(
        session.exec(
            select(ActivityEvent)
            .join(Official, ActivityEvent.official_id == Official.id)
            .where(
                _verified_official_clause(),
                *_date_or_dt_clauses(
                    ActivityEvent.event_date, ActivityEvent.created_at, period_start, period_end
                ),
            )
            .order_by(desc(ActivityEvent.event_date), desc(ActivityEvent.created_at))
            .limit(15)
        )
    )
    judicial_events = [ev for ev in events if ev.kind in ("ruling", "tribunal")]
    civic_events = [ev for ev in events if ev.kind not in ("ruling", "tribunal")]

    trending = _period_trending_officials(
        session, period_start=period_start, period_end=period_end, limit=8
    )

    off_ids = {m.official_id for m in confirmed_moves} | {e.official_id for e in events}
    inst_ids = {m.to_institution_id for m in confirmed_moves if m.to_institution_id is not None} | {
        e.institution_id for e in events if e.institution_id is not None
    }
    officials = _officials_map(session, off_ids)
    institutions = _institutions_map(session, inst_ids)

    _render_kpis(
        pdf,
        [
            ("Confirmed Moves", len(confirmed_moves)),
            ("Civic News Items", curated_count),
            ("Judicial Events", len(judicial_events)),
            ("Trending Officials", len(trending)),
        ],
    )

    _render_section_header(
        pdf,
        "Confirmed Federal & State Office Moves",
        "Approved appointments, confirmations, elections, removals, and transitions in the reporting window.",
    )
    _render_moves_list(
        pdf,
        confirmed_moves,
        officials,
        institutions,
        empty_message="No confirmed federal or state office moves logged in this daily window.",
    )

    _render_section_header(
        pdf,
        "Judicial Developments (Rulings & Tribunals)",
        "Court judgments, statutory tribunals, and judicial updates attributed to verified officials.",
    )
    _render_activity_events(
        pdf,
        judicial_events,
        officials,
        institutions,
        empty_message="No judicial rulings or tribunal proceedings recorded in this window.",
    )

    _render_section_header(
        pdf,
        "Civic Alerts & Policy Headlines",
        f"Curated news items ({curated_count}) and civic activity records ({len(civic_events)}) across Nigerian public institutions.",
    )
    if civic_events:
        _render_activity_events(
            pdf,
            civic_events[:8],
            officials,
            institutions,
            empty_message="",
        )
    if curated_items:
        for item in curated_items[:8]:
            _render_item_block(
                pdf,
                heading=item.title,
                meta=(
                    f"Category: {item.category.upper()}  |  "
                    f"Sentiment: {item.sentiment_label.upper()} ({item.sentiment_score:+.2f})  |  "
                    f"Date: {_fmt_date(item.published_at or item.fetched_at)}"
                ),
                body=item.summary,
                citation=_fmt_citation(item.publisher_domain or "Curated Feed", item.url, item.published_at or item.fetched_at),
            )
    elif not civic_events:
        _render_empty(pdf, "No curated civic alerts or policy headlines recorded in this window.")

    _render_section_header(
        pdf,
        "Trending Public Officials",
        f"Media mention velocity across {curated_count} curated items and {gkg_count} GDELT GKG records.",
    )
    if trending:
        t_rows = []
        for row in trending:
            off_dict = row.get("official") or {}
            t_rows.append(
                [
                    str(off_dict.get("name") or "-"),
                    str(off_dict.get("party_slug") or "-").upper(),
                    str(row.get("mentions_7d", 0)),
                    f"{row.get('avg_sentiment', 0.0):+.2f} ({row.get('label', 'neutral')})",
                ]
            )
        _render_table(pdf, ["Official", "Party", "Mentions", "Avg Tone"], t_rows, [0.42, 0.16, 0.14, 0.28])
    else:
        _render_empty(pdf, "No official media mentions recorded in the selected window.")

    _render_coverage_disclosure(
        pdf,
        period_start=period_start,
        period_end=period_end,
        notes=[
            "Pending and unverified office moves are excluded from the Confirmed Federal & State Moves section.",
            "Mention counts combine matched CuratedItem records and GDELT GKG records for verified active officials.",
        ],
    )

    return {
        "confirmed_moves": len(confirmed_moves),
        "curated_items_count": curated_count,
        "gkg_items_count": gkg_count,
        "judicial_events_count": len(judicial_events),
        "civic_events_count": len(civic_events),
        "trending_count": len(trending),
    }


def _build_state_lga_monitor(
    session: Session,
    pdf: _BriefPDF,
    *,
    period_start: date | None = None,
    period_end: date | None = None,
) -> dict[str, Any]:
    state_regions_count = session.exec(
        select(func.count(AdminRegion.id)).where(AdminRegion.kind == "state")
    ).one()
    lga_regions_count = session.exec(
        select(func.count(AdminRegion.id)).where(AdminRegion.kind == "lga")
    ).one()

    coverage = seat_coverage_summary(session)
    lga_cov = coverage["lga_chairmanships"]

    subnational_insts = list(
        session.exec(
            select(Institution).where(
                Institution.kind.in_(["state_government", "local_government"])
            )
        )
    )
    subnational_inst_ids = {i.id for i in subnational_insts if i.id is not None}

    move_clauses = _date_or_dt_clauses(
        OfficeMove.effective_on, OfficeMove.created_at, period_start, period_end
    )
    period_moves = list(
        session.exec(
            select(OfficeMove)
            .join(Official, OfficeMove.official_id == Official.id)
            .where(_verified_official_clause(), *move_clauses)
            .order_by(desc(OfficeMove.effective_on), desc(OfficeMove.created_at))
        )
    )
    subnational_moves = [
        mv
        for mv in period_moves
        if mv.to_branch == "local_government"
        or (mv.to_institution_id is not None and mv.to_institution_id in subnational_inst_ids)
        or (
            (mv.to_seat_slug or "").startswith("chairman-")
            or (mv.to_seat_slug or "").startswith("governor-")
            or (mv.to_seat_slug or "").startswith("deputy-governor-")
        )
    ][:15]

    caretaker_positions = list(
        session.exec(
            select(Position)
            .join(Official, Position.official_id == Official.id)
            .where(
                _verified_official_clause(),
                current_clause(),
                sa.or_(
                    Position.mandate_kind == "caretaker",
                    sa.and_(Position.branch == "local_government", Position.is_acting == True),  # noqa: E712
                ),
            )
            .order_by(desc(Position.started_on), Position.title)
        )
    )

    all_vacancies = vacant_seats(session)
    all_seats_by_slug = {s.slug: s for s in session.exec(select(OfficeSeat))}
    local_vacancies = [
        v
        for v in all_vacancies
        if (
            str(v.get("seat_slug") or "").startswith(("chairman-", "governor-", "deputy-governor-"))
            or (
                v.get("institution") is not None
                and v["institution"].kind in ("state_government", "local_government")
            )
            or (
                str(v.get("seat_slug") or "") in all_seats_by_slug
                and all_seats_by_slug[str(v.get("seat_slug") or "")].branch == "local_government"
            )
        )
    ]

    off_ids = {m.official_id for m in subnational_moves} | {p.official_id for p in caretaker_positions}
    inst_ids = (
        {m.to_institution_id for m in subnational_moves if m.to_institution_id is not None}
        | {p.institution_id for p in caretaker_positions}
    )
    officials = _officials_map(session, off_ids)
    institutions = _institutions_map(session, inst_ids)

    _render_kpis(
        pdf,
        [
            ("States / FCT", state_regions_count),
            ("LGA Seats Tracked", f"{lga_cov['total']}/774"),
            ("Caretaker / Interim", len(caretaker_positions)),
            ("Sub-National Vacancies", len(local_vacancies)),
        ],
    )

    _render_section_header(
        pdf,
        "774 LGA Chairmanships & Sub-National Coverage",
        "Occupancy status across Nigeria's 774 Local Government Area chairmanships and all tracked canonical seats.",
    )
    cov_rows = [
        [
            "LGA Chairmanships (Target: 774)",
            str(lga_cov["total"]),
            str(lga_cov.get("occupied_verified", 0)),
            str(lga_cov.get("occupied_acting", 0)),
            str(lga_cov.get("confirmed_vacant", 0)),
            str(lga_cov.get("incumbent_unknown", 0)),
        ],
        [
            "All Canonical Seats",
            str(coverage["total_seats"]),
            str(coverage.get("occupied_verified", 0)),
            str(coverage.get("occupied_acting", 0)),
            str(coverage.get("confirmed_vacant", 0)),
            str(coverage.get("incumbent_unknown", 0)),
        ],
    ]
    _render_table(
        pdf,
        ["Scope", "Tracked", "Verified", "Acting", "Vacant", "Unknown"],
        cov_rows,
        [0.35, 0.13, 0.13, 0.13, 0.13, 0.13],
    )

    _render_section_header(
        pdf,
        "State & Local Government Administration Changes",
        "Gubernatorial, state executive, and LGA council office moves recorded in the reporting window.",
    )
    _render_moves_list(
        pdf,
        subnational_moves,
        officials,
        institutions,
        empty_message="No state or LGA administration moves recorded in this window.",
    )

    _render_section_header(
        pdf,
        "Caretaker Committees & Interim Local Leadership",
        "Verified current positions held under caretaker mandates or acting local government designations.",
    )
    if caretaker_positions:
        for pos in caretaker_positions[:15]:
            off = officials.get(pos.official_id)
            inst = institutions.get(pos.institution_id)
            heading = f"{off.name if off else f'Official #{pos.official_id}'} - {pos.title}"
            if inst:
                heading += f" ({inst.name})"
            meta = (
                f"Mandate: {pos.mandate_kind.title()}  |  "
                f"Acting: {'Yes' if pos.is_acting else 'No'}  |  Started: {_fmt_date(pos.started_on)}"
            )
            _render_item_block(
                pdf,
                heading=heading,
                meta=meta,
                citation=_fmt_citation(pos.source_name, pos.source_url, pos.started_on),
                status_color=_AMBER_TEXT,
            )
    else:
        _render_empty(pdf, "No active caretaker or interim LGA chairmanship records detected.")

    _render_section_header(
        pdf,
        "Local & State Seat Vacancies",
        "Sub-national canonical seats confirmed vacant or awaiting successor verification.",
    )
    if local_vacancies:
        vac_rows = []
        for v in local_vacancies[:15]:
            inst = v.get("institution")
            last_off = v.get("last_holder")
            vac_rows.append(
                [
                    str(v.get("title") or v.get("seat_slug") or "-"),
                    inst.name if inst else "-",
                    last_off.name if last_off else "-",
                    _fmt_date(v.get("vacated_on")),
                ]
            )
        _render_table(
            pdf,
            ["Seat / Office", "State / Council", "Last Holder", "Vacated On"],
            vac_rows,
            [0.32, 0.30, 0.24, 0.14],
        )
    else:
        _render_empty(pdf, "No confirmed local or state seat vacancies currently open.")

    _render_coverage_disclosure(
        pdf,
        period_start=period_start,
        period_end=period_end,
        notes=[
            (
                f"Administrative registry contains {state_regions_count} state/FCT region(s) "
                f"and {lga_regions_count} LGA region(s); {lga_cov['total']} of 774 LGA chairmanship seats "
                "are instantiated as canonical OfficeSeat records."
            ),
            (
                f"{lga_cov.get('incumbent_unknown', 0)} tracked LGA chairmanship seat(s) currently have "
                "incumbent_unknown status pending source-backed verification."
            ),
        ],
    )

    return {
        "state_regions": state_regions_count,
        "lga_regions": lga_regions_count,
        "lga_seats_tracked": lga_cov["total"],
        "lga_target": 774,
        "lga_occupied_verified": lga_cov.get("occupied_verified", 0),
        "state_lga_moves": len(subnational_moves),
        "caretaker_roles": len(caretaker_positions),
        "local_vacancies": len(local_vacancies),
    }


def _build_regulatory_policy_monitor(
    session: Session,
    pdf: _BriefPDF,
    *,
    period_start: date | None = None,
    period_end: date | None = None,
) -> dict[str, Any]:
    agency_insts = list(
        session.exec(
            select(Institution)
            .where(Institution.kind == "agency", Institution.active == True)  # noqa: E712
            .order_by(Institution.name)
        )
    )
    agency_inst_ids = {i.id for i in agency_insts if i.id is not None}

    agency_branch_clause = (
        sa.or_(
            Position.branch == "agency",
            Position.institution_id.in_(list(agency_inst_ids)),
        )
        if agency_inst_ids
        else (Position.branch == "agency")
    )
    agency_positions = list(
        session.exec(
            select(Position)
            .join(Official, Position.official_id == Official.id)
            .where(_verified_official_clause(), current_clause(), agency_branch_clause)
            .order_by(Position.institution_id, Position.title)
        )
    )
    agency_pos_ids = {
        p.id
        for p in session.exec(select(Position).where(agency_branch_clause))
        if p.id is not None
    }

    period_moves = list(
        session.exec(
            select(OfficeMove)
            .join(Official, OfficeMove.official_id == Official.id)
            .where(
                _verified_official_clause(),
                *_date_or_dt_clauses(
                    OfficeMove.effective_on, OfficeMove.created_at, period_start, period_end
                ),
            )
            .order_by(desc(OfficeMove.effective_on), desc(OfficeMove.created_at))
        )
    )
    agency_moves = [
        mv
        for mv in period_moves
        if mv.to_branch == "agency"
        or (mv.to_institution_id is not None and mv.to_institution_id in agency_inst_ids)
        or (mv.from_position_id is not None and mv.from_position_id in agency_pos_ids)
    ][:15]

    event_clauses = _date_or_dt_clauses(
        ActivityEvent.event_date, ActivityEvent.created_at, period_start, period_end
    )
    policy_bill_events = list(
        session.exec(
            select(ActivityEvent)
            .join(Official, ActivityEvent.official_id == Official.id)
            .where(
                _verified_official_clause(),
                ActivityEvent.kind.in_(["bill", "hearing", "declaration", "statement"]),
                *event_clauses,
            )
            .order_by(desc(ActivityEvent.event_date), desc(ActivityEvent.created_at))
            .limit(15)
        )
    )
    probe_events = list(
        session.exec(
            select(ActivityEvent)
            .join(Official, ActivityEvent.official_id == Official.id)
            .where(
                _verified_official_clause(),
                ActivityEvent.kind == "probe",
                *event_clauses,
            )
            .order_by(desc(ActivityEvent.event_date), desc(ActivityEvent.created_at))
            .limit(15)
        )
    )

    off_ids = (
        {m.official_id for m in agency_moves}
        | {p.official_id for p in agency_positions}
        | {e.official_id for e in policy_bill_events + probe_events}
    )
    inst_ids = (
        agency_inst_ids
        | {m.to_institution_id for m in agency_moves if m.to_institution_id is not None}
        | {p.institution_id for p in agency_positions}
        | {e.institution_id for e in policy_bill_events + probe_events if e.institution_id is not None}
    )
    officials = _officials_map(session, off_ids)
    institutions = _institutions_map(session, inst_ids)

    _render_kpis(
        pdf,
        [
            ("Tracked Agencies", len(agency_insts)),
            ("Agency Moves", len(agency_moves)),
            ("Bills & Directives", len(policy_bill_events)),
            ("Public Sector Probes", len(probe_events)),
        ],
    )

    _render_section_header(
        pdf,
        "Regulatory Agency Leadership Updates",
        "Confirmed and pending leadership transitions across federal regulators and statutory agencies.",
    )
    _render_moves_list(
        pdf,
        agency_moves,
        officials,
        institutions,
        empty_message="No regulatory agency leadership moves recorded in this window.",
    )

    if agency_positions:
        _render_section_header(
            pdf,
            "Current Verified Regulatory Agency Leadership",
            "Active agency leadership positions on record with source attribution.",
        )
        pos_rows = []
        for pos in agency_positions[:15]:
            off = officials.get(pos.official_id)
            inst = institutions.get(pos.institution_id)
            pos_rows.append(
                [
                    off.name if off else f"Official #{pos.official_id}",
                    pos.title,
                    inst.name if inst else "-",
                    _fmt_date(pos.started_on),
                ]
            )
        _render_table(
            pdf,
            ["Official", "Title", "Agency", "Started"],
            pos_rows,
            [0.26, 0.28, 0.32, 0.14],
        )

    _render_section_header(
        pdf,
        "Policy Directives, Declarations & Legislative Bills",
        "Structured legislative bills, committee hearings, and official policy statements in the window.",
    )
    _render_activity_events(
        pdf,
        policy_bill_events,
        officials,
        institutions,
        empty_message="No legislative bills, hearings, or policy directives recorded in this window.",
    )

    _render_section_header(
        pdf,
        "Public Sector Probes & Oversight Investigations",
        "Legislative, anti-corruption, and regulatory oversight inquiries logged in the reporting period.",
    )
    _render_activity_events(
        pdf,
        probe_events,
        officials,
        institutions,
        empty_message="No public sector probes recorded in this window.",
    )

    _render_coverage_disclosure(
        pdf,
        period_start=period_start,
        period_end=period_end,
        notes=[
            f"Agency scope covers {len(agency_insts)} active institutions classified as regulatory/statutory agencies.",
            "Only source-attributed ActivityEvent and OfficeMove records linked to verified officials are included.",
        ],
    )

    return {
        "tracked_agencies": len(agency_insts),
        "agency_leadership_moves": len(agency_moves),
        "current_agency_heads": len(agency_positions),
        "policy_and_bill_events": len(policy_bill_events),
        "probe_events": len(probe_events),
    }


def _build_government_leadership_directory(
    session: Session,
    pdf: _BriefPDF,
    *,
    period_start: date | None = None,
    period_end: date | None = None,
) -> dict[str, Any]:
    records = list(
        session.exec(
            select(Position, Official, Institution)
            .join(Official, Position.official_id == Official.id)
            .join(Institution, Position.institution_id == Institution.id)
            .where(_verified_official_clause(), current_clause())
            .order_by(Position.branch, Institution.name, Position.title, Official.name)
        )
    )

    federal_rows: list[tuple[Position, Official, Institution]] = []
    judicial_rows: list[tuple[Position, Official, Institution]] = []
    state_local_rows: list[tuple[Position, Official, Institution]] = []
    legislative_rows: list[tuple[Position, Official, Institution]] = []
    other_rows: list[tuple[Position, Official, Institution]] = []

    for pos, off, inst in records:
        if pos.branch == "judicial" or inst.kind in ("judiciary", "tribunal"):
            judicial_rows.append((pos, off, inst))
        elif pos.branch == "legislative" or inst.kind in ("legislature", "committee"):
            legislative_rows.append((pos, off, inst))
        elif pos.branch == "local_government" or inst.kind in ("state_government", "local_government"):
            state_local_rows.append((pos, off, inst))
        elif pos.branch in ("executive", "agency", "military") or inst.kind in ("ministry", "agency"):
            federal_rows.append((pos, off, inst))
        else:
            other_rows.append((pos, off, inst))

    vacancies = vacant_seats(session)
    coverage = seat_coverage_summary(session)
    period_moves = list(
        session.exec(
            select(OfficeMove)
            .join(Official, OfficeMove.official_id == Official.id)
            .where(
                _verified_official_clause(),
                *_date_or_dt_clauses(
                    OfficeMove.effective_on, OfficeMove.created_at, period_start, period_end
                ),
            )
            .order_by(desc(OfficeMove.effective_on), desc(OfficeMove.created_at))
            .limit(10)
        )
    )

    _render_kpis(
        pdf,
        [
            ("Total Incumbents", len(records)),
            ("Federal Exec/Agency", len(federal_rows)),
            ("Judicial & Legislative", len(judicial_rows) + len(legislative_rows)),
            ("State & LGA", len(state_local_rows)),
        ],
    )

    def _render_directory_tier(
        tier_title: str,
        tier_subtitle: str,
        entries: list[tuple[Position, Official, Institution]],
        empty_msg: str,
    ) -> None:
        _render_section_header(pdf, tier_title, tier_subtitle)
        if not entries:
            _render_empty(pdf, empty_msg)
            return
        max_items = 25
        for pos, off, inst in entries[:max_items]:
            seat_part = f"Seat: {pos.seat_slug}" if pos.seat_slug else "Seat: Unmapped"
            acting_part = "  |  ACTING" if pos.is_acting else ""
            party_part = f"  |  Party: {off.party_slug.upper()}" if off.party_slug else ""
            _render_item_block(
                pdf,
                heading=f"{off.name} - {pos.title} ({inst.name})",
                meta=f"{seat_part}  |  Mandate: {pos.mandate_kind.title()}  |  Since: {_fmt_date(pos.started_on)}{acting_part}{party_part}",
                citation=_fmt_citation(pos.source_name, pos.source_url, pos.started_on),
                status_color=_AMBER_TEXT if pos.is_acting else _EMERALD,
            )
        if len(entries) > max_items:
            _render_empty(
                pdf,
                f"Showing top {max_items} of {len(entries)} verified incumbents in this tier; see /seats for full directory.",
            )

    _render_directory_tier(
        "Federal Executive & Regulatory Agencies",
        "Current verified ministers, agency heads, and federal executive appointees with canonical seat citations.",
        federal_rows,
        "No verified current federal executive or agency incumbents recorded.",
    )
    _render_directory_tier(
        "Judiciary Bench Directory",
        "Current verified justices, judges, and tribunal chairs across tracked courts.",
        judicial_rows,
        "No verified current judicial officeholders recorded.",
    )
    _render_directory_tier(
        "National Assembly & Legislative Directory",
        "Current verified Senators, House members, presiding officers, and committee leaders.",
        legislative_rows,
        "No verified current legislative officeholders recorded.",
    )
    _render_directory_tier(
        "State & Local Government Leadership",
        "Current verified Governors, Deputy Governors, state executives, and LGA Chairmen.",
        state_local_rows,
        "No verified current state or local government officeholders recorded.",
    )
    if other_rows:
        _render_directory_tier(
            "Other Verified Public & Party Leadership",
            "Additional verified current leadership positions on record.",
            other_rows,
            "",
        )

    _render_section_header(
        pdf,
        "Directory Updates During Period",
        "Verified office moves effective within the edition's reporting window.",
    )
    if period_moves:
        move_off_ids = {m.official_id for m in period_moves}
        move_inst_ids = {m.to_institution_id for m in period_moves if m.to_institution_id is not None}
        _render_moves_list(
            pdf,
            period_moves,
            _officials_map(session, move_off_ids),
            _institutions_map(session, move_inst_ids),
            empty_message="",
        )
    else:
        _render_empty(pdf, "No leadership changes recorded within this edition's reporting window.")

    _render_coverage_disclosure(
        pdf,
        period_start=period_start,
        period_end=period_end,
        notes=[
            (
                f"Canonical seat coverage: {coverage['total_seats']} tracked seat(s) "
                f"({coverage.get('occupied_verified', 0)} verified occupied, "
                f"{coverage.get('occupied_acting', 0)} acting, "
                f"{len(vacancies)} open vacanc(ies), "
                f"{coverage.get('incumbent_unknown', 0)} incumbent unknown)."
            ),
            "Only positions with temporal_status='current', ended_on IS NULL, and verified official status appear in the incumbent directory.",
        ],
    )

    return {
        "total_incumbents": len(records),
        "federal_executive": len(federal_rows),
        "judicial": len(judicial_rows),
        "state_and_local": len(state_local_rows),
        "legislative": len(legislative_rows),
        "open_vacancies": len(vacancies),
        "period_moves": len(period_moves),
    }


def _fmt_ngn(amount: float | None, *, compact: bool = False) -> str:
    """Format a Naira amount into PDF-safe Helvetica text via _pdf_safe."""
    if amount is None:
        return "N/A"
    val = float(amount)
    if compact:
        abs_val = abs(val)
        if abs_val >= 1_000_000_000_000:
            raw = f"\u20a6{val / 1_000_000_000_000:.2f}T"
        elif abs_val >= 1_000_000_000:
            raw = f"\u20a6{val / 1_000_000_000:.2f}B"
        elif abs_val >= 1_000_000:
            raw = f"\u20a6{val / 1_000_000:.1f}M"
        elif abs_val >= 1_000:
            raw = f"\u20a6{val / 1_000:.1f}K"
        else:
            raw = f"\u20a6{val:,.0f}"
        return _pdf_safe(raw)
    return _pdf_safe(f"\u20a6{val:,.0f}")


def _is_project_delivery_gap(project: GovernmentProject) -> bool:
    """Return True if a project is stalled/abandoned or >50% disbursed with <50% completion."""
    status_l = (project.status or "").strip().lower()
    if status_l in {"stalled", "abandoned"}:
        return True
    if (
        project.budgeted_ngn > 0
        and project.disbursed_ngn is not None
        and (float(project.disbursed_ngn) / float(project.budgeted_ngn)) > 0.50
        and project.completion_pct < 50
    ):
        return True
    return False


def _build_procurement_budget_monitor(
    session: Session,
    pdf: _BriefPDF,
    *,
    period_start: date | None = None,
    period_end: date | None = None,
) -> dict[str, Any]:
    """Build the Public Procurement, Budget & Project Intelligence brief."""
    budgets = list(
        session.exec(
            select(BudgetAllocation).order_by(
                desc(BudgetAllocation.fiscal_year),
                desc(BudgetAllocation.allocated_ngn),
                desc(BudgetAllocation.id),
            )
        )
    )
    awards = list(
        session.exec(
            select(ProcurementAward)
            .where(
                *_date_or_dt_clauses(
                    ProcurementAward.award_date,
                    ProcurementAward.created_at,
                    period_start,
                    period_end,
                )
            )
            .order_by(
                desc(ProcurementAward.award_date),
                desc(ProcurementAward.amount_ngn),
                desc(ProcurementAward.id),
            )
        )
    )
    projects = list(
        session.exec(
            select(GovernmentProject).order_by(
                desc(GovernmentProject.budgeted_ngn),
                desc(GovernmentProject.id),
            )
        )
    )

    inst_ids = (
        {b.institution_id for b in budgets if b.institution_id is not None}
        | {a.institution_id for a in awards if a.institution_id is not None}
        | {p.institution_id for p in projects if p.institution_id is not None}
    )
    reg_ids = (
        {b.region_id for b in budgets if b.region_id is not None}
        | {a.region_id for a in awards if a.region_id is not None}
        | {p.region_id for p in projects if p.region_id is not None}
    )
    institutions = _institutions_map(session, inst_ids)
    regions = (
        {
            r.id: r
            for r in session.exec(select(AdminRegion).where(AdminRegion.id.in_(list(reg_ids))))
            if r.id is not None
        }
        if reg_ids
        else {}
    )

    total_allocated = sum(float(b.allocated_ngn or 0.0) for b in budgets)
    total_expended = sum(float(b.expended_ngn or 0.0) for b in budgets)
    execution_pct = (
        round((total_expended / total_allocated) * 100.0, 1) if total_allocated > 0 else 0.0
    )
    total_awards_ngn = sum(float(a.amount_ngn or 0.0) for a in awards)
    gap_projects = [p for p in projects if _is_project_delivery_gap(p)]

    _render_kpis(
        pdf,
        [
            ("Allocated NGN", _fmt_ngn(total_allocated, compact=True)),
            ("Execution %", f"{execution_pct:.1f}%"),
            ("Awards Total", _fmt_ngn(total_awards_ngn, compact=True)),
            ("Projects Tracked", len(projects)),
            ("Gap Alerts", len(gap_projects)),
        ],
    )

    # 1. Budget Allocations & Expenditure (up to 15 rows)
    _render_section_header(
        pdf,
        "1. Budget Allocations & Expenditure",
        "Public appropriations, expenditure execution rates, and cited fiscal records (top 15 by fiscal year & allocation).",
    )
    if budgets:
        budget_rows: list[list[str]] = []
        for b in budgets[:15]:
            inst = institutions.get(b.institution_id) if b.institution_id else None
            reg = regions.get(b.region_id) if b.region_id else None
            scope_label = inst.name if inst else (reg.name if reg else b.sector.replace("_", " ").title())
            exec_val = (
                f"{(float(b.expended_ngn) / float(b.allocated_ngn)) * 100.0:.1f}%"
                if (b.allocated_ngn > 0 and b.expended_ngn is not None)
                else "N/A"
            )
            budget_rows.append(
                [
                    f"FY{b.fiscal_year} {b.sector.title()}",
                    f"{b.title} ({scope_label})",
                    _fmt_ngn(b.allocated_ngn, compact=True),
                    _fmt_ngn(b.expended_ngn, compact=True),
                    exec_val,
                ]
            )
        _render_table(
            pdf,
            ["FY / Sector", "Budget Line & Scope", "Allocated", "Expended", "Exec %"],
            budget_rows,
            [0.18, 0.38, 0.16, 0.16, 0.12],
        )
        budget_sources = sorted({b.source_name for b in budgets[:15] if b.source_name})
        if budget_sources:
            pdf.ensure_space(8)
            pdf.set_x(pdf.l_margin)
            pdf.set_font("Helvetica", size=7.5)
            pdf.set_text_color(*_SLATE_500)
            pdf.multi_cell(
                pdf.epw,
                3.8,
                _pdf_safe(f"Budget sources cited: {', '.join(budget_sources[:6])}"),
                new_x="LMARGIN",
                new_y="NEXT",
            )
            pdf.set_y(pdf.get_y() + 2.5)
    else:
        _render_empty(pdf, "No budget allocation records available in the database.")

    # 2. Public Procurement Awards (up to 15 rows, respecting [period_start, period_end])
    _render_section_header(
        pdf,
        "2. Public Procurement Contract Awards",
        "Verified contract awards within the reporting period with contractor, RC number, and source citation.",
    )
    if awards:
        for a in awards[:15]:
            inst = institutions.get(a.institution_id) if a.institution_id else None
            reg = regions.get(a.region_id) if a.region_id else None
            inst_part = inst.name if inst else (reg.name if reg else "Public Procuring Entity")
            rc_part = f"RC: {a.contractor_rc_number}" if a.contractor_rc_number else "RC: Not listed"
            ref_part = f"Ref: {a.reference_code}  |  " if a.reference_code else ""
            method_label = (a.procurement_method or "open_competitive").replace("_", " ").title()
            heading = f"{a.title} - {_fmt_ngn(a.amount_ngn, compact=False)}"
            meta = (
                f"Contractor: {a.contractor_name} ({rc_part})  |  "
                f"{inst_part}  |  Method: {method_label}  |  Awarded: {_fmt_date(a.award_date)}"
            )
            body = f"{ref_part}Contract Status: {(a.status or 'awarded').replace('_', ' ').title()}"
            _render_item_block(
                pdf,
                heading=heading,
                meta=meta,
                body=body,
                citation=_fmt_citation(a.source_name, a.source_url, a.award_date),
                status_color=_EMERALD,
            )
        if len(awards) > 15:
            _render_empty(
                pdf,
                f"Showing top 15 of {len(awards)} procurement awards in period; visit /finance for full ledger.",
            )
    else:
        _render_empty(pdf, "No public procurement awards recorded within this edition's reporting window.")

    # 3. Government Project Delivery & Stalled/Gap Alerts
    _render_section_header(
        pdf,
        "3. Government Project Delivery & Stalled/Gap Alerts",
        "Infrastructure and development projects flagging stalled/abandoned status or >50% disbursement with <50% physical completion.",
    )
    if projects:
        ordered_projects = sorted(
            projects,
            key=lambda p: (
                0 if _is_project_delivery_gap(p) else 1,
                -float(p.budgeted_ngn or 0.0),
                p.id or 0,
            ),
        )
        for p in ordered_projects[:15]:
            inst = institutions.get(p.institution_id) if p.institution_id else None
            reg = regions.get(p.region_id) if p.region_id else None
            status_l = (p.status or "announced").strip().lower()
            is_stalled = status_l in {"stalled", "abandoned"}
            disb_pct = (
                round((float(p.disbursed_ngn) / float(p.budgeted_ngn)) * 100.0, 1)
                if (p.budgeted_ngn > 0 and p.disbursed_ngn is not None)
                else None
            )
            is_gap = _is_project_delivery_gap(p)
            alert_suffix = "  |  DELIVERY GAP ALERT" if is_gap else ""
            status_color = _RED_TEXT if is_stalled else (_AMBER_TEXT if is_gap else _EMERALD)
            disb_text = (
                f"{_fmt_ngn(p.disbursed_ngn, compact=True)} ({disb_pct:.0f}%)"
                if disb_pct is not None
                else "Not disclosed"
            )
            meta = (
                f"Status: {status_l.replace('_', ' ').upper()}{alert_suffix}  |  "
                f"Budget: {_fmt_ngn(p.budgeted_ngn, compact=True)}  |  "
                f"Disbursed: {disb_text}  |  Completion: {p.completion_pct}%"
            )
            detail_parts = [f"Sector: {p.sector.replace('_', ' ').title()}"]
            if inst:
                detail_parts.append(f"Entity: {inst.name}")
            if reg:
                detail_parts.append(f"Region: {reg.name}")
            if p.contractor_name:
                detail_parts.append(f"Contractor: {p.contractor_name}")
            if p.summary:
                detail_parts.append(p.summary)
            _render_item_block(
                pdf,
                heading=p.title,
                meta=meta,
                body=" | ".join(detail_parts),
                citation=_fmt_citation(p.source_name, p.source_url, p.announced_on),
                status_color=status_color,
            )
    else:
        _render_empty(pdf, "No government project delivery records available.")

    _render_coverage_disclosure(
        pdf,
        period_start=period_start,
        period_end=period_end,
        notes=[
            (
                "Public-record scope: figures reflect federal and state appropriation records, "
                "public procurement disclosures (including BPP and ministry award notices), and "
                "published agency project monitoring reports."
            ),
            (
                "Delivery-gap indicators flag projects reported as stalled/abandoned or showing "
                ">50% disbursement alongside <50% reported physical completion; these indicators "
                "highlight monitoring variances only and carry no implication of misconduct or liability."
            ),
            (
                "Naira values are formatted with NGN prefixes for PDF typography compatibility."
            ),
        ],
    )

    return {
        "budgets_count": len(budgets),
        "total_allocated_ngn": round(total_allocated, 2),
        "total_expended_ngn": round(total_expended, 2),
        "execution_pct": execution_pct,
        "awards_count": len(awards),
        "total_awards_ngn": round(total_awards_ngn, 2),
        "projects_count": len(projects),
        "delivery_gap_alerts": len(gap_projects),
    }


_BUILDERS = {
    "nigeria-government-brief": _build_nigeria_government_brief,
    "appointments-tracker": _build_appointments_tracker,
    "judiciary-report": _build_judiciary_report,
    "nass-party-monitor": _build_nass_party_monitor,
    "daily-governance-brief": _build_daily_governance_brief,
    "state-lga-monitor": _build_state_lga_monitor,
    "regulatory-policy-monitor": _build_regulatory_policy_monitor,
    "government-leadership-directory": _build_government_leadership_directory,
    "procurement-budget-monitor": _build_procurement_budget_monitor,
}


def _find_existing_report(
    session: Session,
    report_type: str,
    *,
    period_start: date | None,
    period_end: date | None,
    period_label: str,
) -> GeneratedReport | None:
    if period_start is not None and period_end is not None:
        stmt = select(GeneratedReport).where(
            GeneratedReport.report_type == report_type,
            GeneratedReport.period_start == period_start,
            GeneratedReport.period_end == period_end,
        )
    elif period_start is None and period_end is None:
        stmt = select(GeneratedReport).where(
            GeneratedReport.report_type == report_type,
            GeneratedReport.period_label == period_label,
        )
    else:
        stmt = select(GeneratedReport).where(
            GeneratedReport.report_type == report_type,
            GeneratedReport.period_start == period_start
            if period_start is not None
            else GeneratedReport.period_start.is_(None),
            GeneratedReport.period_end == period_end
            if period_end is not None
            else GeneratedReport.period_end.is_(None),
            GeneratedReport.period_label == period_label,
        )
    return session.exec(stmt.order_by(desc(GeneratedReport.id))).first()


def generate_report_pdf(
    session: Session,
    report_type: str,
    *,
    period_label: str | None = None,
    period_start: date | None = None,
    period_end: date | None = None,
    persist: bool = True,
    force: bool = False,
    force_regenerate: bool = False,
    now: datetime | None = None,
) -> tuple[bytes, GeneratedReport | None]:
    """Generate a Gov Insights Pro intelligence brief PDF and optionally persist it."""
    if report_type not in REPORT_CATALOG:
        raise ValueError(
            f"Unsupported report_type {report_type!r}. Expected one of: {', '.join(REPORT_CATALOG)}"
        )
    if period_start is not None and period_end is not None and period_start > period_end:
        raise ValueError("period_start must not be after period_end")

    meta = REPORT_CATALOG[report_type]
    ref_now = now or utcnow()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    clean_label = (period_label or "").strip()
    if period_start is None and period_end is None and not clean_label:
        period_start, period_end, resolved_period = _canonical_period_bounds(
            meta["cadence"], ref_now
        )
    elif clean_label:
        resolved_period = clean_label
    elif period_start is not None and period_end is not None:
        resolved_period = f"{period_start.isoformat()} to {period_end.isoformat()}"
    elif period_start is not None:
        resolved_period = f"From {period_start.isoformat()}"
    else:
        assert period_end is not None
        resolved_period = f"Through {period_end.isoformat()}"

    effective_force = bool(force or force_regenerate)
    if persist and not effective_force:
        existing = _find_existing_report(
            session,
            report_type,
            period_start=period_start,
            period_end=period_end,
            period_label=resolved_period,
        )
        if existing is not None and existing.file_path:
            existing_path = Path(existing.file_path)
            if existing_path.is_file():
                return existing_path.read_bytes(), existing

    pdf = _BriefPDF(title=meta["title"], generated_at=ref_now)
    pdf.add_page()
    _render_banner(pdf, meta, resolved_period)

    builder = _BUILDERS[report_type]
    summary_payload = builder(session, pdf, period_start=period_start, period_end=period_end)
    summary_payload["period_label"] = resolved_period
    summary_payload["period_start"] = period_start.isoformat() if period_start else None
    summary_payload["period_end"] = period_end.isoformat() if period_end else None
    summary_payload["generated_at"] = ref_now.isoformat()

    pdf_bytes = bytes(pdf.output())

    if not persist:
        return pdf_bytes, None

    file_now = utcnow()
    timestamp = f"{file_now.strftime('%Y%m%dT%H%M%S')}-{file_now.microsecond:06d}"
    reports_dir = Path(get_settings().evidence_vault_root) / "reports"
    target = reports_dir / f"{report_type}-{timestamp}.pdf"
    suffix = 1
    while target.exists():
        target = reports_dir / f"{report_type}-{timestamp}-{suffix}.pdf"
        suffix += 1
    _atomic_write_bytes(target, pdf_bytes)

    record = GeneratedReport(
        report_type=report_type,
        period_label=resolved_period,
        period_start=period_start,
        period_end=period_end,
        title=meta["title"],
        file_path=str(target),
        bytes_size=len(pdf_bytes),
        summary_json=json.dumps(summary_payload, ensure_ascii=False),
    )
    session.add(record)
    session.commit()
    session.refresh(record)
    return pdf_bytes, record


def generate_scheduled_reports(
    session: Session,
    *,
    cadence: str,
    now: datetime | None = None,
    force_regenerate: bool = False,
) -> dict[str, Any]:
    """Generate or reuse immutable Pro report editions for all reports matching `cadence`."""
    target_cadence = cadence.strip().lower()
    if target_cadence not in ("daily", "weekly", "monthly"):
        raise ValueError(
            f"Unsupported cadence {cadence!r}. Expected 'daily', 'weekly', or 'monthly'."
        )

    ref_now = now or utcnow()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    p_start, p_end, p_label = _canonical_period_bounds(target_cadence, ref_now)

    generated = 0
    reused = 0
    report_types: list[str] = []

    for report_type, meta in REPORT_CATALOG.items():
        if meta["cadence"].strip().lower() != target_cadence:
            continue
        before_count = session.exec(
            select(func.count(GeneratedReport.id)).where(
                GeneratedReport.report_type == report_type
            )
        ).one()
        generate_report_pdf(
            session,
            report_type,
            period_label=p_label,
            period_start=p_start,
            period_end=p_end,
            persist=True,
            force_regenerate=force_regenerate,
            now=ref_now,
        )
        after_count = session.exec(
            select(func.count(GeneratedReport.id)).where(
                GeneratedReport.report_type == report_type
            )
        ).one()
        if after_count > before_count:
            generated += 1
        else:
            reused += 1
        report_types.append(report_type)

    return {
        "cadence": target_cadence,
        "period_label": p_label,
        "period_start": p_start.isoformat(),
        "period_end": p_end.isoformat(),
        "generated": generated,
        "reused": reused,
        "report_types": report_types,
    }
