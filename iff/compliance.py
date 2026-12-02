# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/compliance.py
# Created:  2026-12-01 04:50 UTC
# Updated:  2026-12-01 09:30 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Fact guard (no invented numbers), banned-phrase filter, required
#           disclaimers, and YouTube description footer.
# ──────────────────────────────────────────────────────────────────────────────
"""Compliance checks run on every script before rendering or publishing."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from iff import config

_NUM_RE = re.compile(r"(?<![A-Za-z])[-+]?\$?\d[\d,]*(?:\.\d+)?\s*(?:%|percent|x\b)?")
_ALWAYS_OK = {str(n) for n in range(13)} | {
    "100", "1,000", "100,000", "26", "50", "20", "15", "30", "60", "90", "24", "365",
}


def _normalize(token: str) -> list[float]:
    """Return candidate float values for a numeric token."""
    t = token.lower().replace("$", "").replace(",", "").replace("percent", "").replace("%", "")
    t = t.replace("x", "").strip().lstrip("+")
    try:
        v = float(t)
    except ValueError:
        return []
    return [v]


def _allowed_values(fact_values: list[str], extra: list[str] | None = None) -> set[float]:
    allowed: set[float] = set()
    for text in list(fact_values) + list(extra or []):
        for tok in _NUM_RE.findall(text):
            for v in _normalize(tok):
                allowed.add(round(v, 4))
                allowed.add(round(abs(v), 4))
                # spoken rounding: 5.43 → 5.4 → 5; 1.23 billion → 1.2
                allowed.add(round(abs(v), 1))
                allowed.add(float(round(abs(v))))
    for s in _ALWAYS_OK:
        allowed.add(float(s.replace(",", "")))
    return allowed


@dataclass
class ComplianceReport:
    unknown_numbers: list[str] = field(default_factory=list)
    banned_phrases: list[str] = field(default_factory=list)
    missing_disclaimer: bool = False

    @property
    def ok(self) -> bool:
        return not (self.unknown_numbers or self.banned_phrases or self.missing_disclaimer)

    def summary(self) -> str:
        if self.ok:
            return "compliance: PASS"
        parts = []
        if self.unknown_numbers:
            parts.append(f"numbers not in fact sheet: {', '.join(self.unknown_numbers[:12])}")
        if self.banned_phrases:
            parts.append(f"banned phrases: {', '.join(self.banned_phrases)}")
        if self.missing_disclaimer:
            parts.append("spoken disclaimer missing")
        return "compliance: FAIL — " + "; ".join(parts)


def check_text(text: str, fact_values: list[str], extra_allowed: list[str] | None = None,
               require_disclaimer: bool = False) -> ComplianceReport:
    rep = ComplianceReport()
    allowed = _allowed_values(fact_values, extra_allowed)
    scrubbed = re.sub(r"S&P\s*500", "S&P", text)          # index name, not a figure
    scrubbed = re.sub(r"\b(?:401\(k\)|10-K|10-Q|8-K)", "", scrubbed)
    for tok in _NUM_RE.findall(scrubbed):
        vals = _normalize(tok)
        if not vals:
            continue
        v = abs(vals[0])
        if 1900 <= v <= 2100 and float(v).is_integer():     # years
            continue
        if not any(abs(v - a) <= max(0.051, a * 0.005) for a in allowed):
            rep.unknown_numbers.append(tok.strip())
    low = text.lower()
    rep.banned_phrases = [p for p in config.BANNED_PHRASES
                          if re.search(r"\b" + re.escape(p) + r"\b", low)]
    if require_disclaimer and "not personalized advice" not in low and \
            "not financial advice" not in low and "educational" not in low and \
            "education" not in low:
        rep.missing_disclaimer = True
    return rep


def description_header() -> str:
    """First lines of every description (visible before 'Show more')."""
    return ("📚 FOR EDUCATIONAL PURPOSES ONLY — not financial advice. "
            f"{config.CHANNEL_MISSION}\n\n")


def enforce_disclaimers(script) -> list[str]:
    """Guarantee spoken disclaimers regardless of what the writer produced.

    * cold open: one-line educational note right after the signature open
    * close: the full spoken disclaimer
    * every Short: the short spoken disclaimer at the end
    Returns a list of fixes applied (for the manifest).
    """
    fixes = []
    sig = config.PRESENTER["signature_open"]
    edu_line = f"Remember: everything here is for education. {config.CHANNEL_MISSION}"
    for seg in script.segments:
        low = seg.narration.lower()
        if seg.key == "cold_open" and "education" not in low:
            if sig in seg.narration:
                seg.narration = seg.narration.replace(sig, f"{sig} {edu_line}", 1)
            else:
                seg.narration = f"{edu_line} {seg.narration}"
            fixes.append("cold_open: added educational note")
        if seg.key == "close" and config.DISCLAIMER_SPOKEN.lower()[:60] not in low:
            seg.narration = f"{config.DISCLAIMER_SPOKEN} {seg.narration}"
            fixes.append("close: added full disclaimer")
    for i, sh in enumerate(script.shorts):
        if config.DISCLAIMER_SHORT_SPOKEN.lower() not in sh.narration.lower():
            sh.narration = f"{sh.narration.rstrip()} {config.DISCLAIMER_SHORT_SPOKEN}"
            fixes.append(f"short {i + 1}: added disclaimer")
    return fixes


def description_footer(ticker: str, portfolio_name: str) -> str:
    return (
        f"\n\n—\n📈 Today's pick: {ticker} → {portfolio_name}\n"
        f"🗂 {config.CHANNEL_NAME}: {config.CHANNEL_TAGLINE}\n"
        f"🌐 Website: {config.SITE_URL}\n"
        "Four $100,000 model portfolios launched Dec 1, 2026 — The Paycheck (income), "
        "The Compounder (growth & income), The Builder (growth) and The Maverick "
        "(aggressive growth) — tracked daily against the S&P 500 and the "
        "US Aggregate Bond index.\n\n"
        f"{config.DISCLAIMER_TEXT}\n"
    )


def youtube_flags() -> dict:
    """Fields the uploader must set for an AI-presented finance video."""
    return {
        "contains_synthetic_media": True,   # realistic AI presenter → must disclose
        "category_id": "27",                # Education
        "made_for_kids": False,
    }
