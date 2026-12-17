"""Right-of-reply and factual correction workflow."""
from __future__ import annotations

from sqlmodel import Session

from app.models import Correction, utcnow


def submit_correction(
    session: Session,
    *,
    official_id: int | None = None,
    institution_id: int | None = None,
    claim_summary: str,
    correction_text: str,
    evidence_url: str | None = None,
    submitter_name: str | None = None,
    submitter_email: str | None = None,
) -> Correction:
    if not claim_summary.strip() or not correction_text.strip():
        raise ValueError("Both claim_summary and correction_text are required")
    row = Correction(
        official_id=official_id,
        institution_id=institution_id,
        claim_summary=claim_summary.strip()[:300],
        correction_text=correction_text.strip()[:2000],
        evidence_url=(evidence_url or "").strip()[:500] or None,
        submitter_name=(submitter_name or "").strip()[:120] or None,
        submitter_email=(submitter_email or "").strip()[:160] or None,
        status="pending",
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def review_correction(session: Session, correction_id: int, *, status: str, note: str | None = None) -> Correction:
    if status not in ("accepted", "rejected"):
        raise ValueError("status must be accepted or rejected")
    row = session.get(Correction, correction_id)
    if not row:
        raise ValueError(f"Correction {correction_id} not found")
    row.status = status
    row.review_note = (note or "").strip()[:500] or None
    row.reviewed_at = utcnow()
    session.add(row)
    session.commit()
    session.refresh(row)
    return row
