"""Subscription & alert dispatch service (with SSRF-validated webhooks and optional SMTP)."""
from __future__ import annotations

import logging
import secrets
import smtplib
from datetime import datetime, timedelta
from email.message import EmailMessage

from sqlmodel import Session, select

from app.config import Settings, get_settings
from app.models import (
    AdminRegion,
    AlertEvent,
    AlertSubscription,
    CuratedItem,
    CuratedItemOfficial,
    Official,
    Position,
    utcnow,
)
from app.net.safe_url import UnsafeUrlError, post_json_public, validate_public_https_url

log = logging.getLogger("alerts.service")

VALID_DIGEST_MODES = ("instant", "daily")


def subscribe_watchlist(
    session: Session,
    *,
    official_id: int | None = None,
    institution_id: int | None = None,
    region_id: int | None = None,
    keyword: str | None = None,
    email: str | None = None,
    webhook_url: str | None = None,
    digest_mode: str = "instant",
) -> AlertSubscription:
    """Create an active alert subscription for an official, institution, region, and/or keyword."""
    clean_email = (email or "").strip() or None
    clean_hook = (webhook_url or "").strip() or None
    clean_kw = (keyword or "").strip() or None
    clean_digest = (digest_mode or "").strip().lower()

    if not clean_email and not clean_hook:
        raise ValueError("Provide an email address or HTTPS webhook URL")
    if clean_hook:
        clean_hook = validate_public_https_url(clean_hook)
    if official_id is None and institution_id is None and region_id is None and not clean_kw:
        raise ValueError("Provide at least one watch target (official, institution, region, or keyword)")
    if clean_digest not in VALID_DIGEST_MODES:
        raise ValueError(f"digest_mode must be one of {VALID_DIGEST_MODES}")

    sub = AlertSubscription(
        official_id=official_id,
        institution_id=institution_id,
        region_id=region_id,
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
            curr_id = base_rid
            visited: set[int] = set()
            while curr_id is not None and curr_id not in visited:
                visited.add(curr_id)
                reg_set.add(curr_id)
                region = regions_by_id.get(curr_id)
                curr_id = region.parent_id if region is not None else None

    return official_institutions, official_regions


def _subscription_matches(
    sub: AlertSubscription,
    *,
    linked_ids: set[int],
    haystack: str,
    official_institutions: dict[int, set[int]],
    official_regions: dict[int, set[int]],
) -> bool:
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
            sent_ok = False
            delivery_failed = False
            if sub.webhook_url:
                try:
                    post_json_public(sub.webhook_url, {"title": ev.title, "url": ev.url})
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
                sub.last_dispatched_at = ref_now
                session.add(sub)
                sent += 1
            elif delivery_failed:
                ev.status = "failed"
                ev.retry_count = 1
                ev.next_retry_at = ref_now + timedelta(minutes=15 * (2 ** ev.retry_count))
                failed += 1
            session.add(ev)
            queued += 1

    session.commit()
    return {"queued": queued, "sent": sent, "failed": failed}
