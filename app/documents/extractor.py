"""Deterministic text extraction, hashing, diffing, and classification for public documents."""
from __future__ import annotations

import difflib
import hashlib
import html
import io
import re
from html.parser import HTMLParser

from app.models import DOCUMENT_KINDS

MAX_PDF_BYTES = 10_000_000
MAX_PDF_PAGES = 60
MAX_TEXT_CHARS = 100_000

_MAX_DIFF_CHARS = 600
_VALID_DOC_KINDS = frozenset(DOCUMENT_KINDS)

_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }
)
_SKIP_TAGS = frozenset({"script", "style"})

# Ordered from most specific to broadest so compound titles resolve accurately.
_CLASSIFICATION_RULES: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    (
        "executive_order",
        (
            re.compile(r"\bexecutive\s+orders?\b", re.IGNORECASE),
            re.compile(r"\bpresidential\s+orders?\b", re.IGNORECASE),
        ),
    ),
    (
        "gazette",
        (
            re.compile(r"\bofficial\s+gazette\b", re.IGNORECASE),
            re.compile(r"\bgazettes?\b", re.IGNORECASE),
        ),
    ),
    (
        "circular",
        (
            re.compile(r"\bservice[- ]wide\s+circular\b", re.IGNORECASE),
            re.compile(r"\bcirculars?\b", re.IGNORECASE),
        ),
    ),
    (
        "judgment",
        (
            re.compile(r"\bjudg(?:e)?ments?\b", re.IGNORECASE),
            re.compile(r"\btribunal\s+ruling\b", re.IGNORECASE),
            re.compile(r"\bsupreme\s+court\b", re.IGNORECASE),
            re.compile(r"\bcourt\s+of\s+appeal\b", re.IGNORECASE),
            re.compile(r"\bfederal\s+high\s+court\b", re.IGNORECASE),
            re.compile(r"\bsuit\s+no\.?\b", re.IGNORECASE),
        ),
    ),
    (
        "contract_award",
        (
            re.compile(r"\bcontract\s+awards?\b", re.IGNORECASE),
            re.compile(r"\baward\s+of\s+contract\b", re.IGNORECASE),
            re.compile(r"\bnotice\s+of\s+award\b", re.IGNORECASE),
            re.compile(r"\bletter\s+of\s+award\b", re.IGNORECASE),
        ),
    ),
    (
        "procurement_notice",
        (
            re.compile(r"\bpublic\s+procurement\b", re.IGNORECASE),
            re.compile(r"\bprocurement\s+notice\b", re.IGNORECASE),
            re.compile(r"\binvitation\s+to\s+tender\b", re.IGNORECASE),
            re.compile(r"\brequest\s+for\s+proposals?\b", re.IGNORECASE),
            re.compile(r"\bexpression\s+of\s+interest\b", re.IGNORECASE),
            re.compile(r"\b(?:bid|tender)\s+notice\b", re.IGNORECASE),
            re.compile(r"\bprocurement\b", re.IGNORECASE),
        ),
    ),
    (
        "audit_report",
        (
            re.compile(r"\baudit\s+reports?\b", re.IGNORECASE),
            re.compile(r"\bauditor[- ]general\b", re.IGNORECASE),
            re.compile(r"\bfinancial\s+audit\b", re.IGNORECASE),
            re.compile(r"\bforensic\s+audit\b", re.IGNORECASE),
            re.compile(r"\baudit\s+quer(?:y|ies)\b", re.IGNORECASE),
        ),
    ),
    (
        "budget",
        (
            re.compile(r"\bappropriation\s+(?:act|bill)\b", re.IGNORECASE),
            re.compile(r"\bsupplementary\s+appropriation\b", re.IGNORECASE),
            re.compile(r"\bmedium[- ]term\s+expenditure\b", re.IGNORECASE),
            re.compile(r"\bmtef\b", re.IGNORECASE),
            re.compile(r"\bfiscal\s+strategy\b", re.IGNORECASE),
            re.compile(r"\bbudgets?\b", re.IGNORECASE),
        ),
    ),
    (
        "bill",
        (
            re.compile(r"\b(?:a\s+)?bill\s+for\s+an\s+act\b", re.IGNORECASE),
            re.compile(r"\b(?:executive|senate|house|national\s+assembly)\s+bill\b", re.IGNORECASE),
            re.compile(r"\b(?:hb|sb)\.?\s*\d+\b", re.IGNORECASE),
            re.compile(r"\bamendment\s+bill\b", re.IGNORECASE),
            re.compile(r"\bbill\b", re.IGNORECASE),
        ),
    ),
    (
        "agreement_mou",
        (
            re.compile(r"\bmemorandum\s+of\s+understanding\b", re.IGNORECASE),
            re.compile(r"\bm\.?o\.?u\.?\b", re.IGNORECASE),
            re.compile(r"\b(?:bilateral|cooperation|concession|joint\s+venture)\s+agreement\b", re.IGNORECASE),
            re.compile(r"\btreat(?:y|ies)\b", re.IGNORECASE),
        ),
    ),
    (
        "development_plan",
        (
            re.compile(r"\bdevelopment\s+plans?\b", re.IGNORECASE),
            re.compile(r"\bnational\s+plan\b", re.IGNORECASE),
            re.compile(r"\bstrategic\s+plan\b", re.IGNORECASE),
            re.compile(r"\bmaster\s+plan\b", re.IGNORECASE),
            re.compile(r"\bagenda\s+20\d{2}\b", re.IGNORECASE),
            re.compile(r"\broadmap\b", re.IGNORECASE),
        ),
    ),
    (
        "consultation",
        (
            re.compile(r"\bpublic\s+consultation\b", re.IGNORECASE),
            re.compile(r"\bstakeholder\s+consultation\b", re.IGNORECASE),
            re.compile(r"\bpublic\s+hearing\b", re.IGNORECASE),
            re.compile(r"\bcall\s+for\s+(?:comments|memoranda|inputs|submissions)\b", re.IGNORECASE),
            re.compile(r"\brequest\s+for\s+comments\b", re.IGNORECASE),
            re.compile(r"\bconsultations?\b", re.IGNORECASE),
        ),
    ),
    (
        "regulatory_notice",
        (
            re.compile(r"\bregulatory\s+notice\b", re.IGNORECASE),
            re.compile(r"\bpublic\s+notice\b", re.IGNORECASE),
            re.compile(r"\bcompliance\s+notice\b", re.IGNORECASE),
            re.compile(r"\bstatutory\s+instrument\b", re.IGNORECASE),
            re.compile(r"\bguidelines?\b", re.IGNORECASE),
            re.compile(r"\bregulations?\b", re.IGNORECASE),
            re.compile(r"\bdirectives?\b", re.IGNORECASE),
        ),
    ),
    (
        "indicator_dataset",
        (
            re.compile(r"\bdatasets?\b", re.IGNORECASE),
            re.compile(r"\bstatistical\s+bulletin\b", re.IGNORECASE),
            re.compile(r"\bconsumer\s+price\s+index\b", re.IGNORECASE),
            re.compile(r"\bgdp\s+(?:report|figures|data)\b", re.IGNORECASE),
            re.compile(r"\binflation\s+report\b", re.IGNORECASE),
            re.compile(r"\bmacroeconomic\s+indicators?\b", re.IGNORECASE),
            re.compile(r"\btime[- ]series\b", re.IGNORECASE),
            re.compile(r"\.(?:csv|xlsx?)\b", re.IGNORECASE),
        ),
    ),
    (
        "project_report",
        (
            re.compile(r"\bproject\s+reports?\b", re.IGNORECASE),
            re.compile(r"\b(?:implementation|completion|progress|monitoring)\s+reports?\b", re.IGNORECASE),
            re.compile(r"\b(?:quarterly|annual)\s+reports?\b", re.IGNORECASE),
            re.compile(r"\bimpact\s+assessment\b", re.IGNORECASE),
        ),
    ),
    (
        "press_release",
        (
            re.compile(r"\bpress\s+releases?\b", re.IGNORECASE),
            re.compile(r"\bpress\s+statements?\b", re.IGNORECASE),
            re.compile(r"\bmedia\s+(?:release|briefing|statement)\b", re.IGNORECASE),
            re.compile(r"\bofficial\s+statement\b", re.IGNORECASE),
            re.compile(r"\bcommuniqu[eé]\b", re.IGNORECASE),
        ),
    ),
)


class _TextHTMLParser(HTMLParser):
    """HTMLParser that ignores script/style bodies and preserves clean spacing."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower in _SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and tag_lower in _BLOCK_TAGS:
            self._chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower in _SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
        elif self._skip_depth == 0 and tag_lower in _BLOCK_TAGS:
            self._chunks.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip_depth == 0 and tag.lower() in _BLOCK_TAGS:
            self._chunks.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._chunks.append(data)

    def handle_entityref(self, name: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(html.unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(html.unescape(f"&#{name};"))

    def get_text(self) -> str:
        return " ".join("".join(self._chunks).split())


def compute_content_sha256(text_or_bytes: str | bytes) -> str:
    """Return the hex SHA-256 digest for text (UTF-8) or raw bytes."""
    data = text_or_bytes.encode("utf-8") if isinstance(text_or_bytes, str) else text_or_bytes
    return hashlib.sha256(data).hexdigest()


def extract_html_text(html_content: str) -> str:
    """Strip scripts, styles, and tags from HTML, unescape entities, and cap length."""
    if not html_content:
        return ""
    parser = _TextHTMLParser()
    parser.feed(html_content)
    parser.close()
    return parser.get_text()[:MAX_TEXT_CHARS]


def extract_pdf_text(pdf_bytes: bytes) -> tuple[str, int]:
    """Extract text from up to ``MAX_PDF_PAGES`` of a PDF, returning ``(text, pages_read)``."""
    if len(pdf_bytes) > MAX_PDF_BYTES:
        raise ValueError(f"PDF payload ({len(pdf_bytes)} bytes) exceeds MAX_PDF_BYTES ({MAX_PDF_BYTES})")
    if not pdf_bytes:
        return "", 0

    try:
        from pypdf import PdfReader
    except ImportError:
        return "", 0

    reader = PdfReader(io.BytesIO(pdf_bytes))
    chunks: list[str] = []
    pages_read = 0
    total_chars = 0

    for page in reader.pages[:MAX_PDF_PAGES]:
        pages_read += 1
        page_text = (page.extract_text() or "").strip()
        if page_text:
            normalized_lines = [" ".join(line.split()) for line in page_text.splitlines() if line.strip()]
            cleaned = "\n".join(normalized_lines)
            if cleaned:
                chunks.append(cleaned)
                total_chars += len(cleaned) + 1
                if total_chars >= MAX_TEXT_CHARS:
                    break

    combined = "\n".join(chunks)[:MAX_TEXT_CHARS]
    return combined, pages_read


def summarize_text_diff(old_text: str | None, new_text: str) -> str:
    """Produce a deterministic unified-diff summary capped at 600 characters."""
    old_lines = (old_text or "").splitlines()
    new_lines = (new_text or "").splitlines()
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile="previous",
            tofile="current",
            lineterm="",
            n=1,
        )
    )
    if not diff_lines:
        return ""
    summary = "\n".join(diff_lines)
    if len(summary) <= _MAX_DIFF_CHARS:
        return summary
    return summary[: _MAX_DIFF_CHARS - 3] + "..."


def classify_document_kind(title: str, text: str = "", url: str = "") -> str:
    """Deterministically classify a public document into ``DOCUMENT_KINDS``."""
    primary_hay = f"{title or ''} {url or ''}".strip()
    for kind, patterns in _CLASSIFICATION_RULES:
        if kind in _VALID_DOC_KINDS and any(p.search(primary_hay) for p in patterns):
            return kind

    full_hay = f"{primary_hay} {(text or '')[:4000]}".strip()
    if full_hay:
        for kind, patterns in _CLASSIFICATION_RULES:
            if kind in _VALID_DOC_KINDS and any(p.search(full_hay) for p in patterns):
                return kind

    return "other"
