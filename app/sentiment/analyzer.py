"""VADER sentiment analyzer augmented with Nigerian civic, judicial, and Pidgin boosters."""
from __future__ import annotations

import re
from functools import lru_cache

from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer

# Single-token VADER lexicon additions/overrides (range approx -4.0 to +4.0).
NIGERIAN_CIVIC_LEXICON: dict[str, float] = {
    # Positive civic, judicial, and Pidgin terms
    "commend": 2.2,
    "commended": 2.2,
    "commends": 2.2,
    "confirmed": 1.8,
    "confirm": 1.4,
    "confirming": 1.6,
    "landmark": 2.4,
    "acquitted": 2.2,
    "acquit": 2.0,
    "acquittal": 2.0,
    "reinstated": 1.9,
    "reinstate": 1.8,
    "vindicated": 2.2,
    "assented": 1.6,
    "inaugurated": 1.6,
    "empowerment": 1.6,
    "transparency": 1.6,
    "accountability": 1.5,
    "uplifted": 1.8,
    # Negative civic, anti-corruption, judicial, and Pidgin terms
    "dismissed": -2.0,
    "dismiss": -1.8,
    "dismissal": -2.0,
    "indicted": -2.6,
    "indict": -2.4,
    "indictment": -2.5,
    "embezzled": -3.2,
    "embezzle": -3.0,
    "embezzlement": -3.0,
    "impeached": -2.8,
    "impeach": -2.6,
    "impeachment": -2.5,
    "suspended": -2.0,
    "suspend": -1.8,
    "suspension": -2.0,
    "sacked": -2.3,
    "sack": -1.8,
    "arraigned": -2.2,
    "remanded": -2.3,
    "convicted": -2.5,
    "nullified": -2.1,
    "looted": -3.0,
    "looting": -3.0,
    "misappropriated": -2.8,
    "bribery": -2.8,
    "wahala": -2.2,
    "chop": -1.8,
}

# Multi-word expressions that VADER's whitespace tokenizer does not score as idioms.
_PHRASE_BOOSTS: tuple[tuple[re.Pattern[str], float], ...] = (
    (re.compile(r"\bsworn\s+in\b", re.IGNORECASE), 0.28),
    (re.compile(r"\bcarry\s+go\b", re.IGNORECASE), 0.28),
    (re.compile(r"\bvote\s+of\s+confidence\b", re.IGNORECASE), 0.26),
    (re.compile(r"\bno\s+confidence\b", re.IGNORECASE), -0.32),
    (re.compile(r"\bthrown\s+out\b", re.IGNORECASE), -0.22),
    (re.compile(r"\bstruck\s+out\b", re.IGNORECASE), -0.20),
    (re.compile(r"\bstepped\s+down\b", re.IGNORECASE), -0.18),
    (re.compile(r"\bghost\s+workers?\b", re.IGNORECASE), -0.28),
    (re.compile(r"\bchop\s+(?:money|budget|fund|funds|allocation|public)\b", re.IGNORECASE), -0.25),
)


@lru_cache(maxsize=1)
def _get_analyzer() -> SentimentIntensityAnalyzer:
    analyzer = SentimentIntensityAnalyzer()
    analyzer.lexicon.update(NIGERIAN_CIVIC_LEXICON)
    return analyzer


def analyze_sentiment(text: str) -> tuple[float, str]:
    """Score civic text and return ``(compound_score, label)``.

    ``label`` is ``"positive"`` when ``compound_score >= 0.05``,
    ``"negative"`` when ``compound_score <= -0.05``, else ``"neutral"``.
    """
    cleaned = " ".join((text or "").split())
    if not cleaned:
        return 0.0, "neutral"

    analyzer = _get_analyzer()
    compound = float(analyzer.polarity_scores(cleaned).get("compound", 0.0))

    boost = 0.0
    for pattern, delta in _PHRASE_BOOSTS:
        if pattern.search(cleaned):
            boost += delta

    score = max(-1.0, min(1.0, compound + boost))
    score = round(score, 4)

    if score >= 0.05:
        return score, "positive"
    if score <= -0.05:
        return score, "negative"
    return score, "neutral"
