"""Subscription & alert dispatch service (with SSRF-validated webhooks)."""
from __future__ import annotations

from sqlmodel import Session, select

from app.models import AlertEvent, AlertSubscription, CuratedItem, CuratedItemOfficial
from app.net.safe_url import UnsafeUrlError, post_json_public, validate_public_https_url


def subscribe_official(
    session: Session,
    *,
    official_id: int,
    email: str | None = None,
    webhook_url: str | None = None,
    keyword: str | None = None,
) -> AlertSubscription:
    clean_email = (email or "").strip() or None
    clean_hook = (webhook_url or "").strip() or None
    clean_kw = (keyword or "").strip() or None
    if not clean_email and not clean_hook:
        raise ValueError("Provide an email address or HTTPS webhook URL")
    if clean_hook:
        clean_hook = validate_public_https_url(clean_hook)

    sub = AlertSubscription(
        official_id=official_id,
        email=clean_email,
        webhook_url=clean_hook,
        keyword=clean_kw,
        active=True,
    )
    session.add(sub)
    session.commit()
    session.refresh(sub)
    return sub


def dispatch_alerts_for_recent_items(session: Session, *, limit: int = 50) -> dict[str, int]:
    subs = list(session.exec(select(AlertSubscription).where(AlertSubscription.active == True)))  # noqa: E712
    if not subs:
        return {"queued": 0, "sent": 0}

    recent_items = list(session.exec(select(CuratedItem).order_by(CuratedItem.id.desc()).limit(limit)))
    links = list(
        session.exec(
            select(CuratedItemOfficial).where(
                CuratedItemOfficial.item_id.in_([i.id for i in recent_items if i.id is not None])
            )
        )
    ) if recent_items else []
    item_officials: dict[int, set[int]] = {}
    for lnk in links:
        item_officials.setdefault(lnk.item_id, set()).add(lnk.official_id)

    queued = sent = 0
    for item in recent_items:
        if item.id is None:
            continue
        linked_ids = item_officials.get(item.id, set())
        haystack = f"{item.title} {item.summary or ''}".lower()
        for sub in subs:
            if sub.official_id and sub.official_id not in linked_ids:
                continue
            if sub.keyword and sub.keyword.lower() not in haystack:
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
            if sub.webhook_url:
                try:
                    post_json_public(sub.webhook_url, {"title": ev.title, "url": ev.url})
                    ev.status = "sent"
                    sent += 1
                except (UnsafeUrlError, Exception):
                    ev.status = "failed"
            session.add(ev)
            queued += 1

    session.commit()
    return {"queued": queued, "sent": sent}
