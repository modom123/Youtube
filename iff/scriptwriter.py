# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/scriptwriter.py
# Created:  2026-12-01 04:55 UTC
# Updated:  2026-12-01 04:55 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Write the daily episode (story-first long-form + Shorts + SEO) with
#           Claude structured outputs, constrained to the FACT SHEET.
#           Includes a deterministic template writer when no API key is set.
# ──────────────────────────────────────────────────────────────────────────────
from __future__ import annotations

import logging
import os
import re

from pydantic import BaseModel, Field

from iff import config
from iff.facts import FactSheet, money, pct

log = logging.getLogger("iff.scriptwriter")


class Segment(BaseModel):
    key: str = Field(description="Segment key, exactly as listed in the show format")
    heading: str = Field(description="On-screen segment title (2–5 words)")
    narration: str = Field(description="What the presenter says, written for the ear")
    on_screen: list[str] = Field(description="2–4 short on-screen bullet captions (≤ 8 words)")


class ShortScript(BaseModel):
    title: str = Field(description="YouTube Shorts title ≤ 70 chars, no clickbait lies")
    narration: str = Field(description="Vertical Short narration, 95–135 words, hook in line 1")
    on_screen: list[str] = Field(description="2–3 big captions")


class VideoScript(BaseModel):
    title: str = Field(description="Long-form title ≤ 70 chars: curiosity + ticker")
    description: str = Field(description="YouTube description, 120–220 words, no disclaimer")
    tags: list[str] = Field(description="12–20 search tags")
    thumbnail_text: str = Field(description="Thumbnail headline, 2–4 words, ALL CAPS")
    thumbnail_subtext: str = Field(description="Thumbnail sub-line ≤ 5 words")
    segments: list[Segment]
    shorts: list[ShortScript] = Field(description="Exactly 3 Shorts")
    pinned_comment: str = Field(description="Engaging pinned-comment question for viewers")


def _system_prompt() -> str:
    p = config.PRESENTER
    seg_list = "\n".join(f"  {i + 1}. key='{k}' — {h}" for i, (k, h) in enumerate(config.SEGMENTS))
    rules = "\n".join(f"- {r}" for r in p["rules"])
    lo, hi = config.TARGET_LONG_WORDS
    return f"""You are the head writer for the YouTube channel "{config.CHANNEL_NAME}".
{config.CHANNEL_TAGLINE}

The presenter is {p['name']}, {p['title']} — an AI character.
Personality: {p['personality']}

SHOW FORMAT (segments, in this exact order and with these exact keys):
{seg_list}

SEGMENT GUIDANCE
- cold_open: open with the signature line "{p['signature_open']}", then exactly this line:
  "Remember: everything here is for education. {config.CHANNEL_MISSION}" Then a vivid true-to-type
  story hook about the company/asset (founding moment, turning point, everyday product the
  viewer touches). Tease the decision. 120–200 words.
- business: how it actually makes money, in plain English. Moat, customers, competitors.
- numbers: walk through the key metrics from the FACT SHEET and say what each means.
- bull_bear: three bull points, three bear points; the bear case gets equal respect.
- decision: if the FACT SHEET names a Portfolio manager, credit them by name. If it lists
  "Manager's reason 1/2/3", walk through all three reasons clearly ("Reason one…"), each
  explained in a sentence or two; then their thesis (conviction, target, stop, horizon). Then: which
  portfolio, why it fits that portfolio's objective, how many dollars and
  shares/contracts were bought, at what price, and the position size. For options state the
  max loss, breakeven and expiration plainly. For forex state the direction, the
  leverage, the margin, what a 1% move is worth, and the interest carry (earned or paid).
  For a short sale explain that it profits if the price falls, that losses grow if it rises,
  and that the portfolio pays borrow fees and any dividends. For a bond state the coupon,
  maturity, current yield, and the default risk of high-yield credit.
- scoreboard: every portfolio's value and return since launch vs. its benchmark, positions
  count, income received; also the S&P 500 and bond index since launch. Honest about laggards.
- close: say this disclaimer verbatim: "{config.DISCLAIMER_SPOKEN}" then ask one question for
  the comments, then end with "{p['signature_close']}"

TOTAL LONG-FORM NARRATION: {lo}–{hi} words (≈ 8.5–11 minutes; mid-roll ads unlock at 8:00).

HARD RULES
{rules}
- Write numbers with digits exactly as they appear in the FACT SHEET (e.g. "5.4%", "$60.21").
  You may round a percentage to one decimal or a whole number. No other numbers, except
  small counting words (one, two, three) and calendar years taken from the summary.
- If a fact is missing from the FACT SHEET, do not mention it.
- No markdown, emojis, or stage directions inside narration.
- Shorts: three standalone 40–55 second vertical scripts — (1) the story hook, (2) the
  single most surprising number explained, (3) the decision + scoreboard. Each ends with
  "Full breakdown on the channel. {config.DISCLAIMER_SHORT_SPOKEN}"
"""


def _user_prompt(fs: FactSheet, summary: str, today: str) -> str:
    return f"""Write today's episode ({today}).

FACT SHEET (the only numbers you may use):
{fs.as_text()}

BUSINESS SUMMARY (background for the story; do not quote numbers from it unless they also
appear in the FACT SHEET):
{summary[:3000] or 'n/a'}
"""


def write_with_claude(fs: FactSheet, summary: str, today: str, feedback: str = "") -> VideoScript:
    import anthropic

    client = anthropic.Anthropic()
    resp = client.beta.messages.parse(
        model=config.CLAUDE_MODEL,
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        thinking={"type": "adaptive"},
        output_config={"effort": config.CLAUDE_EFFORT},
        system=_system_prompt(),
        messages=[{"role": "user", "content": _user_prompt(fs, summary, today) + (
            f"\nREVISION REQUIRED — the previous draft failed compliance: {feedback}\n"
            "Remove or correct every flagged item." if feedback else "")}],
        output_format=VideoScript,
    )
    if resp.stop_reason == "refusal":
        raise RuntimeError(f"Claude declined the request: {resp.stop_details}")
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("Script truncated (max_tokens); retry or lower length targets")
    script = resp.parsed_output
    if script is None:
        raise RuntimeError("Claude returned no parsable script")
    return _normalize(script)


def _normalize(script: VideoScript) -> VideoScript:
    """Ensure segments are in show order with the expected keys."""
    by_key = {s.key: s for s in script.segments}
    ordered = []
    for key, heading in config.SEGMENTS:
        seg = by_key.get(key)
        if seg is None:
            raise RuntimeError(f"Script missing segment {key!r}")
        if not seg.heading:
            seg.heading = heading
        ordered.append(seg)
    script.segments = ordered
    script.shorts = script.shorts[:3]
    return script


# ── Template writer (no API key / offline) ───────────────────────────────────
def _fact(fs: FactSheet, label_prefix: str) -> str | None:
    for k, v in fs.lines:
        if k.startswith(label_prefix):
            return v
    return None


def write_template(fs: FactSheet, summary: str, today: str, trade: dict | None,
                   scoreboard: list[dict]) -> VideoScript:
    """Deterministic, fact-only script. Plainer than Claude's, but always correct."""
    p = config.PRESENTER
    spec = config.PORTFOLIOS[fs.portfolio_key]
    name, tk = fs.name, fs.ticker
    # Template only quotes summary sentences without digits (fact-guard safe).
    sents = split_sentences(summary)
    clean = [x for x in sents if not any(ch.isdigit() for ch in x)]
    first = clean[0] if clean else f"{name} is today's pick."
    rest = " ".join(clean[1:4])
    at = fs.context.get("asset_type", "stock")

    numbers = []
    for label in ("Price", "Market cap", "Revenue growth", "Profit margin", "P/E (trailing)",
                  "Dividend yield", "Dividend frequency", "5-year dividend growth", "Beta",
                  "1-year total return", "5-year total return", "Worst drop", "Expense ratio",
                  "Breakeven", "Days to expiration", "Implied volatility"):
        v = _fact(fs, label)
        if v:
            numbers.append(f"{label}: {v}.")
    bull = [r for k, r in fs.lines if k == "Why it fits"] or ["It fits the portfolio's rules."]
    bear = []
    if _fact(fs, "Worst drop"):
        bear.append(f"It has fallen as much as {_fact(fs, 'Worst drop')} from a peak in the "
                    "last five years, so expect bumps.")
    if _fact(fs, "P/E (trailing)"):
        bear.append(f"Valuation matters: it trades at {_fact(fs, 'P/E (trailing)')} times "
                    "trailing earnings.")
    if at == "option":
        bear.append("Options can expire worthless. The whole premium is at risk.")
    bear.append("Any single company can disappoint. That is why no position starts above "
                "a few percent of the portfolio.")

    pm = _fact(fs, "Portfolio manager")
    pm_line = ""
    why = [v for k, v in fs.lines if k.startswith("Manager's reason")]
    if why:
        words = ("one", "two", "three")
        pm_line += " Here are the three reasons. " + " ".join(
            f"Reason {words[i]}: {r.rstrip('.')}." for i, r in enumerate(why[:3]))
    if pm:
        pm_line = f" This call comes from {pm}." + pm_line
        if _fact(fs, "Manager's thesis"):
            pm_line += " In their words: " + _fact(fs, "Manager's thesis")
    if trade:
        q = _fact(fs, "Quantity bought")
        decision = (f"Today {name} goes into {spec.name}. The objective there is simple: "
                    f"{spec.objective} We invested {money(trade['amount'])}, buying {q} at "
                    f"{_fact(fs, 'Purchase price')}. That is {_fact(fs, 'Position size')} of the "
                    f"portfolio.")
        if at == "option":
            decision += (f" The most we can lose is the premium. Breakeven is "
                         f"{_fact(fs, 'Breakeven')} by {_fact(fs, 'Contract') or 'expiration'}.")
    else:
        decision = f"{name} fits {spec.name}. Today is a research-only episode, no trade."
    decision += pm_line

    board_lines = []
    for b in scoreboard:
        line = (f"{b['name']} is worth {money(b['nav'])}, {pct(b['return'], 2, True)} since "
                f"launch")
        if b.get("benchmark_return") is not None:
            line += f", against {pct(b['benchmark_return'], 2, True)} for its benchmark"
        board_lines.append(line + f", with {b['positions']} positions.")

    segs = [
        ("cold_open", (f"{p['signature_open']} Remember: everything here is for education. "
                       f"{config.CHANNEL_MISSION} {first} Stick with me, because by the end of "
                       f"this episode you'll know exactly why {tk} is going into one of our "
                       "portfolios.")),
        ("business", rest or f"Here is how {name} makes money."),
        ("numbers", "Let's look at the numbers. " + " ".join(numbers)),
        ("bull_bear", "First, the bull case. " + " ".join(bull) + " Now the bear case. "
                      + " ".join(bear)),
        ("decision", decision),
        ("scoreboard", "Time for the scoreboard. " + " ".join(board_lines)),
        ("close", (f"{config.DISCLAIMER_SPOKEN} Would you have put {tk} in this portfolio? "
                   f"Tell me in the comments. {p['signature_close']}")),
    ]
    headings = dict(config.SEGMENTS)

    def lab(label, prefix):
        v = _fact(fs, prefix)
        return f"{label}: {v}" if v else None

    bullets = {
        "cold_open": [name, f"Pick for the {spec.short.title()} portfolio"],
        "business": [x for x in (snap_line(fs, "Sector"), snap_line(fs, "Industry"),
                                 lab("Employees", "Employees")) if x],
        "numbers": [x for x in (lab("Yield", "Dividend yield"), lab("1-yr return", "1-year total"),
                                lab("P/E", "P/E (trailing)"), lab("Revenue growth", "Revenue growth"),
                                lab("Beta", "Beta"), lab("Breakeven", "Breakeven")) if x][:4],
        "bull_bear": ["Bull: " + bull[0][:40], "Bear: " + bear[0][:40]],
        "decision": [x for x in (lab("Invested", "Amount invested"), lab("Bought", "Quantity bought"),
                                 lab("Size", "Position size")) if x] or [spec.name],
        "scoreboard": [f"{b['short'].title()}: {pct(b['return'], 2, True)}" for b in scoreboard][:4],
        "close": ["New pick every day", "Model portfolios, not advice"],
    }
    segments = [Segment(key=k, heading=headings[k], narration=t.strip(),
                        on_screen=bullets.get(k) or [spec.name])
                for k, t in segs]
    shorts = [
        ShortScript(title=f"The story behind {tk}"[:70],
                    narration=f"{first} {rest} That is why {tk} just joined {spec.name}. "
                              "Full breakdown on the channel. {config.DISCLAIMER_SHORT_SPOKEN}",
                    on_screen=[short_name(name).title(), spec.short]),
        ShortScript(title=f"{tk}: today's pick for the {spec.short} portfolio"[:70],
                    narration=f"{decision} Full breakdown on the channel.",
                    on_screen=["Today's pick", "TODAY'S PICK"]),
    ]
    return VideoScript(
        title=f"{name} ({tk}) joins {spec.name} | Pick of the Day"[:100],
        description=(f"Today's pick is {name} ({tk}) for {spec.name} ({spec.target_return}). "
                     f"{first} We go through the story, the business, the numbers, the bull and "
                     "bear case, the exact trade, and the live scoreboard for all four "
                     "portfolios against the S&P 500 and the bond market."),
        tags=[tk, name, spec.name, "investing", "stock analysis", "dividend investing",
              "model portfolio", "stock of the day", "investing for beginners",
              "portfolio update", "S&P 500"],
        thumbnail_text=short_name(name),
        thumbnail_subtext=(f"{_fact(fs, 'Dividend yield')} YIELD" if fs.portfolio_key == "income"
                           and _fact(fs, "Dividend yield") else f"{spec.short} PICK"),
        segments=segments,
        shorts=shorts,
        pinned_comment=f"Would you buy {tk} today? What should tomorrow's pick be?",
    )


_ABBREV = re.compile(r"(?:\b[A-Z]\.){1,3}$|\b(?:Inc|Corp|Co|Ltd|No|St|Mr|Ms|Dr|vs|etc|Jr|Sr)\.$")


def split_sentences(text: str) -> list[str]:
    """Sentence split that survives U.S., Inc., Co. and similar abbreviations."""
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])", (text or "").strip())
    out: list[str] = []
    for p in parts:
        if out and _ABBREV.search(out[-1]):
            out[-1] = f"{out[-1]} {p}"
        else:
            out.append(p)
    return [o.strip() for o in out if o.strip()]


def short_name(name: str) -> str:
    words = [w for w in re.sub(r"[,.]", "", name).split()
             if w.lower() not in ("inc", "corp", "corporation", "co", "ltd", "plc", "the",
                                  "company", "holdings", "group", "sa", "nv", "ag")]
    return " ".join(words[:2]).upper()[:18] or name.upper()[:18]


def snap_line(fs: FactSheet, label: str) -> str | None:
    v = _fact(fs, label)
    return f"{label}: {v}" if v else None


def write_script(fs: FactSheet, summary: str, today: str, trade: dict | None,
                 scoreboard: list[dict], force_template: bool = False,
                 feedback: str = "") -> tuple[VideoScript, str]:
    """Return (script, writer) where writer is 'claude' or 'template'."""
    has_creds = bool(os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN"))
    if not force_template and has_creds:
        try:
            return write_with_claude(fs, summary, today, feedback), "claude"
        except Exception as e:  # noqa: BLE001
            log.error("Claude script failed (%s) — falling back to template writer", e)
    return write_template(fs, summary, today, trade, scoreboard), "template"


def full_narration(script: VideoScript) -> str:
    return "\n\n".join(s.narration for s in script.segments)


def word_count(text: str) -> int:
    return len(text.split())
