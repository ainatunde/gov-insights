"""Evidence-backed relationship inference for Nigerian politicians, judges, and officials.

Adapted from tv-insights/app/people/relations.py:
- Every inferred edge uses a canonical `relation_key` (`lo:hi:relation:context_kind:context_id`).
- Every edge stores structured JSON `evidence` and `source_url`.
- Edges no longer supported by DB evidence are marked `status = "withdrawn"` (never deleted).
- Operator-entered edges (`method == "owner"`) are never overwritten or withdrawn.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date
from itertools import combinations
from typing import Any

from sqlmodel import Session, select

from app.models import (
    AdminRegion,
    EducationRecord,
    Institution,
    OfficeMove,
    Official,
    OfficialRelation,
    Position,
    utcnow,
)

MAX_SCHOOL_COHORT_PAIRING = 40
MAX_ALUMNI_FALLBACK = 30
MAX_WORK_COHORT = 50

# Broad national bodies where membership alone is a roster, not a close working tie,
# unless they share a smaller committee/cabinet/bench/ministry/agency/LGA.
ROSTER_INSTITUTION_SLUGS = frozenset({"senate-of-nigeria", "house-of-representatives-nigeria"})

LAW_SCHOOL_KINDS = frozenset({"law_school"})
SCHOOL_KINDS = frozenset({"school", "university", "law_school", "military_academy"})


DOCUMENTED_RELATIONS = frozenset({"appointed_by", "deputy_to", "family_of", "grew_up_together"})
DIRECTED_RELATIONS = frozenset({"deputy_to", "appointed_by"})
SHARED_ATTRIBUTE_RELATIONS = frozenset({"same_school_alumni", "same_lga_cohort"})
PRESERVED_METHODS = frozenset({"owner", "wikidata", "official"})


def tier_for_relation(relation: str, method: str = "rule") -> str:
    """Distinguish documented ties from overlapping service and passive shared attributes."""
    if method == "owner" or relation in DOCUMENTED_RELATIONS:
        return "documented"
    if relation in SHARED_ATTRIBUTE_RELATIONS:
        return "shared_attribute"
    return "overlapping_service"


def relation_key(a: int, b: int, relation: str, context_kind: str, context_id: int | None) -> str:
    lo, hi = sorted((a, b))
    return f"{lo}:{hi}:{relation}:{context_kind}:{context_id or 0}"


def _year_overlap(s1: int | None, e1: int | None, s2: int | None, e2: int | None) -> tuple[bool, int | None, int | None]:
    """Return `(overlaps, overlap_start, overlap_end)` when both intervals have at least one year."""
    if s1 is None and e1 is None:
        return False, None, None
    if s2 is None and e2 is None:
        return False, None, None
    a_start = s1 if s1 is not None else (e1 - 3 if e1 is not None else None)
    a_end = e1 if e1 is not None else (s1 + 4 if s1 is not None else None)
    b_start = s2 if s2 is not None else (e2 - 3 if e2 is not None else None)
    b_end = e2 if e2 is not None else (s2 + 4 if s2 is not None else None)
    if a_start is None or a_end is None or b_start is None or b_end is None:
        return False, None, None
    lo = max(a_start, b_start)
    hi = min(a_end, b_end)
    if lo <= hi:
        return True, lo, hi
    # Close graduation/bar-call cohort (within 1 year)
    if e1 is not None and e2 is not None and abs(e1 - e2) <= 1:
        return True, min(e1, e2), max(e1, e2)
    return False, None, None


def _date_overlap(p1: Position, p2: Position, current_year: int) -> tuple[bool, int | None, int | None]:
    d1_start = p1.started_on
    d1_end = (
        p1.ended_on
        if p1.ended_on is not None
        else (date(current_year, 12, 31) if p1.temporal_status == "current" else None)
    )
    d2_start = p2.started_on
    d2_end = (
        p2.ended_on
        if p2.ended_on is not None
        else (date(current_year, 12, 31) if p2.temporal_status == "current" else None)
    )
    if d1_start is None or d2_start is None or d1_end is None or d2_end is None:
        return False, None, None
    if d1_end < d1_start or d2_end < d2_start:
        return False, None, None
    lo = max(d1_start, d2_start)
    hi = min(d1_end, d2_end)
    if lo <= hi:
        return True, lo.year, hi.year
    return False, None, None


def _proposals(session: Session) -> dict[str, dict[str, Any]]:
    officials = {
        o.id: o
        for o in session.exec(select(Official).where(Official.active == True, Official.publication_status == "verified"))  # noqa: E712
        if o.id is not None
    }
    if not officials:
        return {}

    institutions = {i.id: i for i in session.exec(select(Institution)) if i.id is not None}
    regions = {r.id: r for r in session.exec(select(AdminRegion)) if r.id is not None}
    current_year = utcnow().year
    out: dict[str, dict[str, Any]] = {}

    def add(
        a: int,
        b: int,
        relation: str,
        context_kind: str,
        context_id: int | None,
        context_label: str,
        confidence: float,
        evidence_item: dict[str, Any],
        *,
        overlap_start: int | None = None,
        overlap_end: int | None = None,
        temporal_status: str = "historical",
        source_url: str | None = None,
        is_directed: bool = False,
        direction_source_id: int | None = None,
    ) -> None:
        if a == b or a not in officials or b not in officials:
            return
        lo, hi = sorted((a, b))
        key = relation_key(lo, hi, relation, context_kind, context_id)
        directed = is_directed or (relation in DIRECTED_RELATIONS)
        row = out.setdefault(
            key,
            {
                "official_a_id": lo,
                "official_b_id": hi,
                "relation": relation,
                "context_kind": context_kind,
                "context_id": context_id,
                "context_label": context_label,
                "overlap_start_year": overlap_start,
                "overlap_end_year": overlap_end,
                "temporal_status": temporal_status,
                "confidence": confidence,
                "source_url": source_url,
                "is_directed": directed,
                "direction_source_id": direction_source_id,
                "evidence": [],
            },
        )
        row["evidence"].append(evidence_item)
        if not row["source_url"] and source_url:
            row["source_url"] = source_url
        if directed:
            row["is_directed"] = True
        if row["direction_source_id"] is None and direction_source_id is not None:
            row["direction_source_id"] = direction_source_id

    # 1. Education & Nigerian Law School cohorts
    by_school: dict[int, list[EducationRecord]] = defaultdict(list)
    for edu in session.exec(select(EducationRecord)):
        if edu.official_id in officials and edu.institution_id in institutions:
            by_school[edu.institution_id].append(edu)

    for inst_id, records in by_school.items():
        inst = institutions[inst_id]
        if len(records) < 2:
            continue
        is_law_school = inst.kind in LAW_SCHOOL_KINDS or "law school" in inst.name.lower()
        # Deduplicate per official keeping earliest/richest record
        per_official: dict[int, EducationRecord] = {}
        for rec in records:
            prev = per_official.get(rec.official_id)
            if prev is None or (rec.start_year is not None and prev.start_year is None):
                per_official[rec.official_id] = rec
        items = list(per_official.values())
        if len(items) > MAX_SCHOOL_COHORT_PAIRING:
            # Only evaluate dated records when a university has very large rosters
            items = [r for r in items if r.start_year is not None or r.end_year is not None][:MAX_SCHOOL_COHORT_PAIRING]

        alumni_pairs = 0
        for r1, r2 in combinations(items, 2):
            overlaps, oy_start, oy_end = _year_overlap(r1.start_year, r1.end_year, r2.start_year, r2.end_year)
            if overlaps:
                rel = "same_law_school_cohort" if is_law_school else "same_school_cohort"
                conf = 0.90 if is_law_school else 0.85
                span = f"{oy_start}–{oy_end}" if oy_start and oy_end and oy_start != oy_end else str(oy_start or oy_end or "")
                label = f"{inst.name} ({span})" if span else inst.name
                add(
                    r1.official_id,
                    r2.official_id,
                    rel,
                    "school",
                    inst_id,
                    label,
                    conf,
                    {
                        "kind": "education_overlap",
                        "school": inst.name,
                        "a_years": [r1.start_year, r1.end_year],
                        "b_years": [r2.start_year, r2.end_year],
                        "sources": [r1.source_url, r2.source_url],
                    },
                    overlap_start=oy_start,
                    overlap_end=oy_end,
                    temporal_status="historical",
                    source_url=r1.source_url or r2.source_url,
                )
            elif alumni_pairs < MAX_ALUMNI_FALLBACK:
                alumni_pairs += 1
                add(
                    r1.official_id,
                    r2.official_id,
                    "same_school_alumni",
                    "school",
                    inst_id,
                    f"{inst.name} (alumni, years unconfirmed)",
                    0.55,
                    {
                        "kind": "education_alumni",
                        "school": inst.name,
                        "sources": [r1.source_url, r2.source_url],
                    },
                    temporal_status="historical",
                    source_url=r1.source_url or r2.source_url,
                )

    # 1b. Bar call year cohort fallback for lawyers/judges without explicit Law School EducationRecord
    lawyers_by_bar: dict[int, list[Official]] = defaultdict(list)
    law_school_inst = next((i for i in institutions.values() if i.kind in LAW_SCHOOL_KINDS), None)
    for off in officials.values():
        if off.bar_call_year:
            lawyers_by_bar[off.bar_call_year].append(off)
    for bar_year, group in lawyers_by_bar.items():
        if len(group) < 2:
            continue
        ctx_id = law_school_inst.id if law_school_inst else 0
        ctx_name = law_school_inst.name if law_school_inst else "Nigerian Bar"
        for o1, o2 in combinations(group[:MAX_SCHOOL_COHORT_PAIRING], 2):
            add(
                o1.id,
                o2.id,
                "same_law_school_cohort",
                "school",
                ctx_id,
                f"{ctx_name} (Called to Bar {bar_year})",
                0.88,
                {"kind": "bar_call_year", "year": bar_year},
                overlap_start=bar_year,
                overlap_end=bar_year,
                temporal_status="historical",
            )

    # 2. Worked together: overlapping Position dates at focused Institutions (courts, cabinets, committees, ministries, LGAs)
    by_inst: dict[int, list[Position]] = defaultdict(list)
    for pos in session.exec(select(Position)):
        if pos.official_id in officials and pos.institution_id in institutions:
            if pos.temporal_status == "unknown":
                continue
            by_inst[pos.institution_id].append(pos)

    for inst_id, pos_list in by_inst.items():
        inst = institutions[inst_id]
        if inst.slug in ROSTER_INSTITUTION_SLUGS or len(pos_list) < 2:
            continue
        if len(pos_list) > MAX_WORK_COHORT:
            continue
        for p1, p2 in combinations(pos_list, 2):
            if p1.official_id == p2.official_id:
                continue
            overlaps, oy_start, oy_end = _date_overlap(p1, p2, current_year)
            if not overlaps:
                continue
            if inst.kind == "judiciary":
                rel = "served_on_same_bench"
                conf = 0.90
                ctx_kind = "court"
            elif inst.kind == "committee":
                rel = "served_on_same_committee"
                conf = 0.85
                ctx_kind = "institution"
            elif inst.kind in ("ministry", "state_government") and (
                "council" in inst.name.lower()
                or "executive" in inst.name.lower()
                or "cabinet" in inst.name.lower()
                or "minister" in p1.title.lower()
                or "commissioner" in p1.title.lower()
            ):
                rel = "served_in_same_cabinet"
                conf = 0.88
                ctx_kind = "institution"
            else:
                rel = "worked_together"
                conf = 0.82
                ctx_kind = "institution"

            t_status = "current" if (p1.temporal_status == "current" and p2.temporal_status == "current") else "historical"
            span = f"{oy_start}–{oy_end}" if oy_start != oy_end else str(oy_start)
            add(
                p1.official_id,
                p2.official_id,
                rel,
                ctx_kind,
                inst_id,
                f"{inst.name} ({span})",
                conf,
                {
                    "kind": "position_overlap",
                    "institution": inst.name,
                    "a_title": p1.title,
                    "b_title": p2.title,
                    "overlap": [oy_start, oy_end],
                    "sources": [p1.source_url, p2.source_url],
                },
                overlap_start=oy_start,
                overlap_end=oy_end,
                temporal_status=t_status,
                source_url=p1.source_url or p2.source_url,
            )

    # 3. Same LGA & birth cohort ("grew up in same LGA cohort")
    by_lga: dict[int, list[Official]] = defaultdict(list)
    for off in officials.values():
        if off.lga_region_id and off.birth_year:
            by_lga[off.lga_region_id].append(off)
    for lga_id, group in by_lga.items():
        if len(group) < 2 or len(group) > MAX_SCHOOL_COHORT_PAIRING:
            continue
        reg = regions.get(lga_id)
        lga_name = reg.name if reg else "LGA"
        for o1, o2 in combinations(group, 2):
            if o1.birth_year and o2.birth_year and abs(o1.birth_year - o2.birth_year) <= 3:
                add(
                    o1.id,
                    o2.id,
                    "same_lga_cohort",
                    "lga",
                    lga_id,
                    f"{lga_name} LGA (birth years {o1.birth_year}/{o2.birth_year})",
                    0.50,
                    {
                        "kind": "lga_birth_cohort",
                        "lga": lga_name,
                        "a_birth_year": o1.birth_year,
                        "b_birth_year": o2.birth_year,
                    },
                    overlap_start=min(o1.birth_year, o2.birth_year),
                    overlap_end=max(o1.birth_year, o2.birth_year),
                    temporal_status="historical",
                )

    # 4. Governor <-> Deputy Governor / President <-> VP pairing on same executive body & term
    exec_positions = [
        p for p in session.exec(select(Position))
        if p.official_id in officials and p.branch == "executive" and p.temporal_status != "unknown"
    ]
    exec_by_inst: dict[int, list[Position]] = defaultdict(list)
    for p in exec_positions:
        exec_by_inst[p.institution_id].append(p)
    for inst_id, plist in exec_by_inst.items():
        inst = institutions.get(inst_id)
        if not inst or len(plist) < 2:
            continue
        for p1, p2 in combinations(plist, 2):
            if p1.official_id == p2.official_id:
                continue
            overlaps, oy_start, oy_end = _date_overlap(p1, p2, current_year)
            if not overlaps:
                continue
            t1, t2 = p1.title.lower(), p2.title.lower()
            principal_id: int | None = None
            if ("governor" in t1 and "deputy" not in t1 and "deputy governor" in t2) or (
                "president" in t1 and "vice" not in t1 and "vice president" in t2
            ):
                principal_id = p1.official_id
            elif ("governor" in t2 and "deputy" not in t2 and "deputy governor" in t1) or (
                "president" in t2 and "vice" not in t2 and "vice president" in t1
            ):
                principal_id = p2.official_id

            if principal_id is not None:
                t_status = "current" if (p1.temporal_status == "current" and p2.temporal_status == "current") else "historical"
                add(
                    p1.official_id,
                    p2.official_id,
                    "deputy_to",
                    "institution",
                    inst_id,
                    f"{inst.name} ({oy_start}–{oy_end})",
                    0.95,
                    {"kind": "principal_deputy_overlap", "a_title": p1.title, "b_title": p2.title},
                    overlap_start=oy_start,
                    overlap_end=oy_end,
                    temporal_status=t_status,
                    source_url=p1.source_url or p2.source_url,
                    is_directed=True,
                    direction_source_id=principal_id,
                )

    # Suppress unused import warning while keeping OfficeMove available for future move-based links
    _ = OfficeMove
    return out


def reconcile_relationships(session: Session) -> dict[str, int]:
    """Recompute all inferred OfficialRelation rows idempotently, preserving curated/external overrides."""
    proposed = _proposals(session)
    existing = {r.relation_key: r for r in session.exec(select(OfficialRelation))}
    now = utcnow()
    created = updated = withdrawn = kept_owner = 0

    for key, data in proposed.items():
        ev_json = json.dumps(data["evidence"], ensure_ascii=False)
        row = existing.get(key)
        tier = tier_for_relation(data["relation"], method="rule")
        if row is None:
            row = OfficialRelation(
                relation_key=key,
                official_a_id=data["official_a_id"],
                official_b_id=data["official_b_id"],
                relation=data["relation"],
                evidence_tier=tier,
                is_directed=data.get("is_directed", False),
                direction_source_id=data.get("direction_source_id"),
                context_kind=data["context_kind"],
                context_id=data["context_id"],
                context_label=data["context_label"],
                overlap_start_year=data["overlap_start_year"],
                overlap_end_year=data["overlap_end_year"],
                temporal_status=data["temporal_status"],
                evidence=ev_json,
                source_url=data["source_url"],
                method="rule",
                confidence=data["confidence"],
                status="shown",
                first_seen_at=now,
                decided_at=now,
            )
            session.add(row)
            created += 1
        elif row.method in PRESERVED_METHODS:
            kept_owner += 1
        else:
            row.evidence_tier = tier
            row.is_directed = data.get("is_directed", False)
            row.direction_source_id = data.get("direction_source_id")
            row.context_label = data["context_label"]
            row.overlap_start_year = data["overlap_start_year"]
            row.overlap_end_year = data["overlap_end_year"]
            row.temporal_status = data["temporal_status"]
            row.evidence = ev_json
            row.source_url = data["source_url"]
            row.confidence = data["confidence"]
            row.status = "shown"
            row.reason = None
            row.decided_at = now
            session.add(row)
            updated += 1

    # Withdraw rule-based rows whose evidence no longer holds (never touch PRESERVED_METHODS)
    for key, row in existing.items():
        if key not in proposed and row.method not in PRESERVED_METHODS and row.status != "withdrawn":
            row.status = "withdrawn"
            row.reason = "evidence_no_longer_supported"
            row.decided_at = now
            session.add(row)
            withdrawn += 1

    session.commit()
    return {"created": created, "updated": updated, "withdrawn": withdrawn, "kept_owner": kept_owner}
