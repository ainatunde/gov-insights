"""Subscription & alert dispatch service (with SSRF-validated webhooks and optional SMTP)."""
from __future__ import annotations

import hashlib
import logging
import secrets
import smtplib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any

from sqlalchemy import and_, or_
from sqlmodel import Session, select

from app.config import Settings, get_settings
from app.models import (
    AdminRegion,
    AlertEvent,
    AlertSubscription,
    CuratedItem,
    CuratedItemOfficial,
    GovernmentProject,
    Official,
    Position,
    ProjectOfficialAttribution,
    ProjectOrganizationRole,
    ProjectStatusEvent,
    utcnow,
)
from app.net.safe_url import UnsafeUrlError, post_json_public, validate_public_https_url

log = logging.getLogger("alerts.service")

VALID_DIGEST_MODES = ("instant", "daily")

MATERIAL_PROJECT_EVENT_KINDS: tuple[str, ...] = (
    "new_agreement",
    "signing",
    "financing_secured",
    "award",
    "groundbreaking",
    "deadline_revision",
    "cost_revision",
    "commissioning",
    "operational",
    "cancellation",
    "suspension",
    "status_change",
)

MATERIAL_PROJECT_TO_STATUSES: tuple[str, ...] = (
    "mou_signed",
    "financing_secured",
    "contract_awarded",
    "mobilisation",
    "under_implementation",
    "completed",
    "commissioned",
    "operational",
    "cancelled",
    "suspended",
    "delayed",
    "mou_expired",
)


def subscribe_watchlist(
    session: Session,
    *,
    official_id: int | None = None,
    institution_id: int | None = None,
    region_id: int | None = None,
    project_id: int | None = None,
    sector: str | None = None,
    administration_label: str | None = None,
    keyword: str | None = None,
    email: str | None = None,
    webhook_url: str | None = None,
    digest_mode: str = "instant",
) -> AlertSubscription:
    """Create an active alert subscription for an official, institution, region, project, sector, administration, and/or keyword."""
    clean_email = (email or "").strip() or None
    clean_hook = (webhook_url or "").strip() or None
    clean_sector = (sector or "").strip().lower() or None
    clean_admin = (administration_label or "").strip() or None
    clean_kw = (keyword or "").strip() or None
    clean_digest = (digest_mode or "").strip().lower()

    if not clean_email and not clean_hook:
        raise ValueError("Provide an email address or HTTPS webhook URL")
    if clean_hook:
        clean_hook = validate_public_https_url(clean_hook)
    if (
        official_id is None
        and institution_id is None
        and region_id is None
        and project_id is None
        and not clean_sector
        and not clean_admin
        and not clean_kw
    ):
        raise ValueError(
            "Provide at least one watch target (official, institution, region, project, sector, administration, or keyword)"
        )
    if clean_digest not in VALID_DIGEST_MODES:
        raise ValueError(f"digest_mode must be one of {VALID_DIGEST_MODES}")

    sub = AlertSubscription(
        official_id=official_id,
        institution_id=institution_id,
        region_id=region_id,
        project_id=project_id,
        sector=clean_sector,
        administration_label=clean_admin,
        keyword=clean_kw,
        email=clean_email,
        webhook_url=clean_hook,
        digest_mode=clean_digest,
        unsubscribe_token=secrets.token_urlsafe(24),
        active=True,
    )
    session.add(sub)
    session.commit()
    session.refresh(sub)
    return sub


def subscribe_official(
    session: Session,
    *,
    official_id: int,
    email: str | None = None,
    webhook_url: str | None = None,
    keyword: str | None = None,
) -> AlertSubscription:
    """Create an active alert subscription scoped to a single official."""
    return subscribe_watchlist(
        session,
        official_id=official_id,
        email=email,
        webhook_url=webhook_url,
        keyword=keyword,
    )


def unsubscribe_by_token(session: Session, token: str) -> bool:
    """Deactivate an alert subscription matching ``token``; returns False if blank or not found."""
    clean_token = (token or "").strip()
    if not clean_token:
        return False
    sub = session.exec(
        select(AlertSubscription).where(AlertSubscription.unsubscribe_token == clean_token)
    ).first()
    if sub is None:
        return False
    sub.active = False
    session.add(sub)
    session.commit()
    return True


def _send_alert_email(
    settings: Settings,
    *,
    to_email: str,
    title: str,
    body: str,
    url: str | None,
) -> None:
    msg = EmailMessage()
    msg["Subject"] = f"[Gov Insights] {title}"
    msg["From"] = settings.smtp_from
    msg["To"] = to_email
    lines = [body]
    if url:
        lines.append(f"\nSource: {url}")
    msg.set_content("\n".join(lines))

    smtp = smtplib.SMTP(settings.smtp_host.strip(), settings.smtp_port, timeout=10)
    try:
        if settings.smtp_port == 587:
            smtp.ehlo()
            smtp.starttls()
            smtp.ehlo()
        if settings.smtp_user:
            smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(msg)
    finally:
        try:
            smtp.quit()
        except Exception:  # noqa: BLE001
            pass


def _expand_region_ancestors(
    base_region_id: int | None,
    regions_by_id: dict[int, AdminRegion],
) -> set[int]:
    """Return ``base_region_id`` and all parent region IDs walking up ``AdminRegion.parent_id``."""
    result: set[int] = set()
    curr_id = base_region_id
    visited: set[int] = set()
    while curr_id is not None and curr_id not in visited:
        visited.add(curr_id)
        result.add(curr_id)
        region = regions_by_id.get(curr_id)
        curr_id = region.parent_id if region is not None else None
    return result


def _load_official_affiliations(
    session: Session,
    official_ids: set[int],
) -> tuple[dict[int, set[int]], dict[int, set[int]]]:
    """Build official -> institution_ids (active positions) and official -> region_ids (including parent regions)."""
    if not official_ids:
        return {}, {}

    official_institutions: dict[int, set[int]] = {}
    for pos in session.exec(select(Position).where(Position.official_id.in_(official_ids))):
        if pos.ended_on is None and pos.temporal_status not in ("former", "historical"):
            official_institutions.setdefault(pos.official_id, set()).add(pos.institution_id)

    regions_by_id = {
        r.id: r
        for r in session.exec(select(AdminRegion))
        if r.id is not None
    }

    official_regions: dict[int, set[int]] = {}
    for off in session.exec(select(Official).where(Official.id.in_(official_ids))):
        if off.id is None:
            continue
        reg_set = official_regions.setdefault(off.id, set())
        for base_rid in (off.state_region_id, off.lga_region_id):
            reg_set.update(_expand_region_ancestors(base_rid, regions_by_id))

    return official_institutions, official_regions


def _subscription_matches(
    sub: AlertSubscription,
    *,
    linked_ids: set[int],
    haystack: str,
    official_institutions: dict[int, set[int]],
    official_regions: dict[int, set[int]],
) -> bool:
    if (
        sub.project_id is not None
        or (sub.sector or "").strip()
        or (sub.administration_label or "").strip()
    ):
        return False
    clean_kw = (sub.keyword or "").strip().lower()
    if (
        sub.official_id is None
        and sub.institution_id is None
        and sub.region_id is None
        and not clean_kw
    ):
        return False
    if sub.official_id is not None and sub.official_id not in linked_ids:
        return False
    if sub.institution_id is not None and not any(
        sub.institution_id in official_institutions.get(oid, set()) for oid in linked_ids
    ):
        return False
    if sub.region_id is not None and not any(
        sub.region_id in official_regions.get(oid, set()) for oid in linked_ids
    ):
        return False
    if clean_kw and clean_kw not in haystack:
        return False
    return True


def _deliver_alert_event(
    session: Session,
    *,
    sub: AlertSubscription,
    ev: AlertEvent,
    settings: Settings,
    smtp_configured: bool,
    ref_now: datetime,
    webhook_payload: dict[str, Any] | None = None,
) -> tuple[bool, bool]:
    """Send webhook and/or SMTP email for ``ev`` and update delivery status & retry tracking."""
    sent_ok = False
    delivery_failed = False
    if sub.webhook_url:
        payload = webhook_payload if webhook_payload is not None else {"title": ev.title, "url": ev.url}
        try:
            post_json_public(sub.webhook_url, payload)
            sent_ok = True
        except (UnsafeUrlError, Exception):  # noqa: BLE001
            delivery_failed = True
    if sub.email and smtp_configured:
        try:
            _send_alert_email(settings, to_email=sub.email, title=ev.title, body=ev.body, url=ev.url)
            sent_ok = True
        except Exception as exc:  # noqa: BLE001
            log.warning("SMTP alert delivery failed for %s: %s", sub.email, exc)
            delivery_failed = True

    if sent_ok and not delivery_failed:
        ev.status = "sent"
        ev.next_retry_at = None
        sub.last_dispatched_at = ref_now
        session.add(sub)
    elif delivery_failed:
        ev.status = "failed"
        ev.retry_count = (ev.retry_count or 0) + 1
        ev.next_retry_at = ref_now + timedelta(minutes=15 * (2 ** min(ev.retry_count, 6)))
    session.add(ev)
    return ev.status == "sent", ev.status == "failed"


def process_alert_retries(
    session: Session,
    *,
    limit: int = 50,
    max_retries: int = 5,
    now: datetime | None = None,
) -> dict[str, int]:
    """Re-attempt delivery for due failed AlertEvents and queued events with an active transport."""
    ref_now = now or utcnow()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    else:
        ref_now = ref_now.astimezone(timezone.utc)

    settings = get_settings()
    smtp_configured = bool((settings.smtp_host or "").strip())

    failed_due = and_(
        AlertEvent.status == "failed",
        AlertEvent.next_retry_at.is_not(None),  # type: ignore[union-attr]
        AlertEvent.next_retry_at <= ref_now,  # type: ignore[operator]
    )
    if smtp_configured:
        queued_deliverable = AlertEvent.status == "queued"
    else:
        queued_deliverable = and_(
            AlertEvent.status == "queued",
            AlertSubscription.webhook_url.is_not(None),  # type: ignore[union-attr]
            AlertSubscription.webhook_url != "",
        )

    rows = list(
        session.exec(
            select(AlertEvent, AlertSubscription)
            .join(AlertSubscription, AlertEvent.subscription_id == AlertSubscription.id)
            .where(
                AlertSubscription.active == True,  # noqa: E712
                or_(failed_due, queued_deliverable),
            )
            .order_by(AlertEvent.id.asc())  # type: ignore[union-attr]
            .limit(limit)
        )
    )

    processed = sent = failed = permanently_failed = 0
    for ev, sub in rows:
        processed += 1
        was_sent, was_failed = _deliver_alert_event(
            session,
            sub=sub,
            ev=ev,
            settings=settings,
            smtp_configured=smtp_configured,
            ref_now=ref_now,
        )
        if was_sent:
            sent += 1
        elif was_failed:
            if (ev.retry_count or 0) >= max_retries:
                ev.status = "permanently_failed"
                ev.next_retry_at = None
                session.add(ev)
                permanently_failed += 1
            else:
                failed += 1

    session.commit()
    return {
        "processed": processed,
        "sent": sent,
        "failed": failed,
        "permanently_failed": permanently_failed,
    }


def dispatch_alerts_for_recent_items(
    session: Session,
    *,
    limit: int = 50,
    now: datetime | None = None,
) -> dict[str, int]:
    """Match recent curated items against active subscriptions and dispatch or queue alert events."""
    subs = list(session.exec(select(AlertSubscription).where(AlertSubscription.active == True)))  # noqa: E712
    if not subs:
        return {"queued": 0, "sent": 0, "failed": 0}

    ref_now = now or utcnow()
    settings = get_settings()
    smtp_configured = bool((settings.smtp_host or "").strip())

    recent_items = list(session.exec(select(CuratedItem).order_by(CuratedItem.id.desc()).limit(limit)))
    item_ids = [i.id for i in recent_items if i.id is not None]
    links = (
        list(session.exec(select(CuratedItemOfficial).where(CuratedItemOfficial.item_id.in_(item_ids))))
        if item_ids
        else []
    )
    item_officials: dict[int, set[int]] = {}
    all_official_ids: set[int] = set()
    for lnk in links:
        item_officials.setdefault(lnk.item_id, set()).add(lnk.official_id)
        all_official_ids.add(lnk.official_id)

    official_institutions, official_regions = _load_official_affiliations(session, all_official_ids)

    queued = sent = failed = 0
    for item in recent_items:
        if item.id is None:
            continue
        linked_ids = item_officials.get(item.id, set())
        haystack = f"{item.title} {item.summary or ''}".lower()
        for sub in subs:
            if sub.id is None:
                continue
            if not _subscription_matches(
                sub,
                linked_ids=linked_ids,
                haystack=haystack,
                official_institutions=official_institutions,
                official_regions=official_regions,
            ):
                continue
            already = session.exec(
                select(AlertEvent).where(AlertEvent.subscription_id == sub.id, AlertEvent.url == item.url)
            ).first()
            if already:
                continue
            ev = AlertEvent(
                subscription_id=sub.id,
                title=item.title,
                body=(item.summary or item.title)[:400],
                url=item.url,
                status="queued",
            )
            was_sent, was_failed = _deliver_alert_event(
                session,
                sub=sub,
                ev=ev,
                settings=settings,
                smtp_configured=smtp_configured,
                ref_now=ref_now,
            )
            if was_sent:
                sent += 1
            elif was_failed:
                failed += 1
            queued += 1

    session.commit()
    return {"queued": queued, "sent": sent, "failed": failed}


def _has_any_project_target(sub: AlertSubscription) -> bool:
    return any(
        (
            sub.project_id is not None,
            sub.official_id is not None,
            sub.institution_id is not None,
            sub.region_id is not None,
            bool((sub.sector or "").strip()),
            bool((sub.administration_label or "").strip()),
            bool((sub.keyword or "").strip()),
        )
    )


def _project_subscription_matches(
    sub: AlertSubscription,
    *,
    proj: GovernmentProject,
    official_ids: set[int],
    institution_ids: set[int],
    region_ids: set[int],
    admin_labels: set[str],
    haystack: str,
) -> bool:
    if not _has_any_project_target(sub):
        return False
    if sub.project_id is not None and sub.project_id != proj.id:
        return False
    if sub.official_id is not None and sub.official_id not in official_ids:
        return False
    if sub.institution_id is not None and sub.institution_id not in institution_ids:
        return False
    if sub.region_id is not None and sub.region_id not in region_ids:
        return False
    clean_sector = (sub.sector or "").strip().lower()
    if clean_sector and clean_sector != (proj.sector or "").strip().lower():
        return False
    clean_admin = (sub.administration_label or "").strip().lower()
    if clean_admin and not any(clean_admin in lbl for lbl in admin_labels):
        return False
    clean_kw = (sub.keyword or "").strip().lower()
    if clean_kw and clean_kw not in haystack:
        return False
    return True


def _load_existing_dedupe_keys(session: Session, candidate_keys: list[str]) -> set[str]:
    existing: set[str] = set()
    chunk_size = 500
    for idx in range(0, len(candidate_keys), chunk_size):
        chunk = candidate_keys[idx : idx + chunk_size]
        if not chunk:
            continue
        for key in session.exec(select(AlertEvent.dedupe_key).where(AlertEvent.dedupe_key.in_(chunk))):
            if key:
                existing.add(key)
    return existing


def dispatch_project_event_alerts(
    session: Session,
    *,
    limit: int = 50,
    now: datetime | None = None,
) -> dict[str, int]:
    """Match recent material project status events against active subscriptions with syndication-proof deduplication."""
    subs = [
        sub
        for sub in session.exec(select(AlertSubscription).where(AlertSubscription.active == True))  # noqa: E712
        if sub.id is not None and _has_any_project_target(sub)
    ]
    if not subs:
        return {"queued": 0, "sent": 0, "failed": 0, "deduped": 0}

    rows = list(
        session.exec(
            select(ProjectStatusEvent, GovernmentProject)
            .join(GovernmentProject, ProjectStatusEvent.project_id == GovernmentProject.id)
            .where(
                GovernmentProject.publication_status == "verified",
                or_(
                    ProjectStatusEvent.event_kind.in_(MATERIAL_PROJECT_EVENT_KINDS),
                    ProjectStatusEvent.to_status.in_(MATERIAL_PROJECT_TO_STATUSES),
                ),
            )
            .order_by(ProjectStatusEvent.id.desc())
            .limit(limit)
        )
    )
    if not rows:
        return {"queued": 0, "sent": 0, "failed": 0, "deduped": 0}

    project_ids = {proj.id for _, proj in rows if proj.id is not None}
    project_officials: dict[int, set[int]] = {}
    project_admin_labels: dict[int, set[str]] = {}
    for _, proj in rows:
        if proj.id is None:
            continue
        off_set = project_officials.setdefault(proj.id, set())
        if proj.overseeing_official_id is not None:
            off_set.add(proj.overseeing_official_id)
        adm_set = project_admin_labels.setdefault(proj.id, set())
        if (proj.administration_label or "").strip():
            adm_set.add(proj.administration_label.strip().lower())

    for attr in session.exec(
        select(ProjectOfficialAttribution).where(ProjectOfficialAttribution.project_id.in_(project_ids))
    ):
        project_officials.setdefault(attr.project_id, set()).add(attr.official_id)
        if (attr.administration_label or "").strip():
            project_admin_labels.setdefault(attr.project_id, set()).add(attr.administration_label.strip().lower())

    project_institutions: dict[int, set[int]] = {}
    for _, proj in rows:
        if proj.id is None:
            continue
        inst_set = project_institutions.setdefault(proj.id, set())
        if proj.institution_id is not None:
            inst_set.add(proj.institution_id)
    for role in session.exec(
        select(ProjectOrganizationRole).where(ProjectOrganizationRole.project_id.in_(project_ids))
    ):
        project_institutions.setdefault(role.project_id, set()).add(role.institution_id)

    regions_by_id = {
        r.id: r
        for r in session.exec(select(AdminRegion))
        if r.id is not None
    }
    project_regions: dict[int, set[int]] = {
        proj.id: _expand_region_ancestors(proj.region_id, regions_by_id)
        for _, proj in rows
        if proj.id is not None
    }

    matches: list[tuple[AlertSubscription, ProjectStatusEvent, GovernmentProject, str]] = []
    candidate_keys: list[str] = []
    for ev_row, proj in rows:
        if proj.id is None:
            continue
        official_ids = project_officials.get(proj.id, set())
        institution_ids = project_institutions.get(proj.id, set())
        region_ids = project_regions.get(proj.id, set())
        admin_labels = project_admin_labels.get(proj.id, set())
        haystack = (
            f"{proj.title} {proj.summary or ''} {proj.sector or ''} "
            f"{ev_row.title} {ev_row.summary or ''} {ev_row.excerpt or ''} "
            f"{ev_row.event_kind} {ev_row.to_status}"
        ).lower()
        origin_key = ev_row.reporting_origin_key or (ev_row.source_name or "").strip().lower()
        for sub in subs:
            if not _project_subscription_matches(
                sub,
                proj=proj,
                official_ids=official_ids,
                institution_ids=institution_ids,
                region_ids=region_ids,
                admin_labels=admin_labels,
                haystack=haystack,
            ):
                continue
            dedupe_key = hashlib.sha1(
                f"{sub.id}:{proj.id}:{ev_row.event_kind}:{ev_row.to_status}:{ev_row.event_date or ''}:{origin_key}".encode(
                    "utf-8"
                )
            ).hexdigest()
            matches.append((sub, ev_row, proj, dedupe_key))
            candidate_keys.append(dedupe_key)

    if not matches:
        return {"queued": 0, "sent": 0, "failed": 0, "deduped": 0}

    seen_dedupe_keys = _load_existing_dedupe_keys(session, list(dict.fromkeys(candidate_keys)))
    ref_now = now or utcnow()
    settings = get_settings()
    smtp_configured = bool((settings.smtp_host or "").strip())

    queued = sent = failed = deduped = 0
    for sub, ev_row, proj, dedupe_key in matches:
        if dedupe_key in seen_dedupe_keys:
            deduped += 1
            continue
        seen_dedupe_keys.add(dedupe_key)

        event_title = (
            ev_row.title
            if proj.title.lower() in ev_row.title.lower()
            else f"{proj.title}: {ev_row.title}"
        )
        body_src = ev_row.summary or ev_row.excerpt or f"Status: {ev_row.to_status} ({ev_row.event_kind})"
        ev = AlertEvent(
            subscription_id=sub.id,  # type: ignore[arg-type]
            title=event_title,
            body=body_src[:400],
            url=ev_row.source_url or proj.source_url,
            dedupe_key=dedupe_key,
            status="queued",
        )
        was_sent, was_failed = _deliver_alert_event(
            session,
            sub=sub,
            ev=ev,
            settings=settings,
            smtp_configured=smtp_configured,
            ref_now=ref_now,
            webhook_payload={
                "title": ev.title,
                "url": ev.url,
                "project_id": proj.id,
                "project_slug": proj.slug,
                "event_kind": ev_row.event_kind,
                "to_status": ev_row.to_status,
            },
        )
        if was_sent:
            sent += 1
        elif was_failed:
            failed += 1
        queued += 1

    session.commit()
    return {"queued": queued, "sent": sent, "failed": failed, "deduped": deduped}
