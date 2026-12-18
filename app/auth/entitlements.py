"""Gov Insights Pro subscriber tier entitlements (adapted from tv-insights/app/auth/entitlements.py)."""
from __future__ import annotations

import hashlib
import secrets
from enum import Enum

from fastapi import Depends, Header, HTTPException, Request, status
from sqlmodel import Session, select

from app.database import get_session
from app.models import SubscriberKey

SUBSCRIBER_KEY_HEADER = "X-Subscriber-Key"
PRO_COOKIE_NAME = "gov_pro_key"


class PlanTier(str, Enum):
    FREE = "free"
    PRO = "pro"
    ENTERPRISE = "enterprise"


class Feature(str, Enum):
    PUBLIC_PROFILES = "public_profiles"
    CONNECTIONS_EXPLORER = "connections_explorer"
    VACANCY_TRACKER = "vacancy_tracker"
    DATA_EXPORT = "data_export"
    PRO_REPORTS_WEEKLY = "pro_reports_weekly"
    PRO_REPORTS_MONTHLY = "pro_reports_monthly"
    PRO_REPORTS_DAILY = "pro_reports_daily"
    API_BULK = "api_bulk"


_FREE: frozenset[Feature] = frozenset({
    Feature.PUBLIC_PROFILES,
    Feature.CONNECTIONS_EXPLORER,
    Feature.VACANCY_TRACKER,
    Feature.DATA_EXPORT,
})
_PRO: frozenset[Feature] = _FREE | {
    Feature.PRO_REPORTS_WEEKLY,
    Feature.PRO_REPORTS_MONTHLY,
}
_ENTERPRISE: frozenset[Feature] = _PRO | {
    Feature.PRO_REPORTS_DAILY,
    Feature.API_BULK,
}

TIER_FEATURES: dict[PlanTier, frozenset[Feature]] = {
    PlanTier.FREE: _FREE,
    PlanTier.PRO: _PRO,
    PlanTier.ENTERPRISE: _ENTERPRISE,
}


def hash_subscriber_key(raw_key: str) -> str:
    return hashlib.sha256((raw_key or "").strip().encode("utf-8")).hexdigest()


def create_subscriber_key(
    session: Session,
    *,
    org_name: str,
    org_type: str = "other",
    email: str,
    plan_tier: str = "pro",
) -> tuple[SubscriberKey, str]:
    """Create a hashed institutional subscriber key and return `(row, raw_key_once)`."""
    tier = plan_tier.strip().lower()
    if tier not in (PlanTier.FREE.value, PlanTier.PRO.value, PlanTier.ENTERPRISE.value):
        tier = PlanTier.PRO.value

    raw_key = f"gi_{tier}_{secrets.token_urlsafe(24)}"
    row = SubscriberKey(
        org_name=org_name.strip()[:160],
        org_type=(org_type or "other").strip()[:40],
        email=email.strip()[:160],
        key_hash=hash_subscriber_key(raw_key),
        key_prefix=raw_key[:14],
        plan_tier=tier,
        active=True,
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return row, raw_key


def resolve_plan_tier(
    request: Request,
    session: Session,
    x_subscriber_key: str | None = None,
) -> tuple[PlanTier, SubscriberKey | None]:
    raw = (x_subscriber_key or request.headers.get(SUBSCRIBER_KEY_HEADER) or request.cookies.get(PRO_COOKIE_NAME) or "").strip()
    if not raw:
        return PlanTier.FREE, None
    digest = hash_subscriber_key(raw)
    sub = session.exec(
        select(SubscriberKey).where(SubscriberKey.key_hash == digest, SubscriberKey.active == True)
    ).first()
    if not sub:
        return PlanTier.FREE, None
    try:
        return PlanTier(sub.plan_tier), sub
    except ValueError:
        return PlanTier.FREE, None


def features_for(tier: PlanTier) -> frozenset[Feature]:
    return TIER_FEATURES.get(tier, _FREE)


def require_entitlement(feature: Feature):
    """FastAPI dependency factory raising HTTP 402 when the resolved tier lacks `feature`."""

    def _check(
        request: Request,
        x_subscriber_key: str | None = Header(default=None),
        session: Session = Depends(get_session),
    ) -> PlanTier:
        tier, _ = resolve_plan_tier(request, session, x_subscriber_key=x_subscriber_key)
        if feature not in features_for(tier):
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail=f"Gov Insights Pro subscription required for {feature.value}",
            )
        return tier

    return _check
