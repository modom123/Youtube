# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/research.py
# Created:  2026-12-01 06:55 UTC
# Updated:  2026-12-01 06:55 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Ticker lookup & research for the Investment Hub: search-as-you-type,
#           research dossier (facts, fit per portfolio, sizing, charts, news),
#           and an optional Claude analyst brief grounded in the fact sheet.
# ──────────────────────────────────────────────────────────────────────────────
from __future__ import annotations

import logging
import os
import time

from pydantic import BaseModel, Field

from iff import config, rules
from iff import market_data as md
from iff.facts import build_fact_sheet
from iff.ledger import Ledger, position_value

log = logging.getLogger("iff.research")
_CACHE: dict[str, tuple[float, dict]] = {}
CACHE_SECONDS = 600


def search(query: str, limit: int = 8) -> list[dict]:
    """Autocomplete suggestions (stocks, ETFs, funds) plus option/forex hints."""
    q = (query or "").strip()
    if len(q) < 1:
        return []
    inst = md.parse_instrument(q)
    if inst["asset_type"] in ("option", "forex"):
        return [{"symbol": inst["symbol"], "name": q, "type": inst["asset_type"].upper(),
                 "exchange": ""}]
    try:
        import yfinance as yf
        quotes = yf.Search(q, max_results=limit).quotes or []
    except Exception as e:  # noqa: BLE001
        log.warning("search failed: %s", e)
        return []
    return [{"symbol": x.get("symbol"), "name": x.get("longname") or x.get("shortname") or "",
             "type": x.get("quoteType", ""), "exchange": x.get("exchDisp", "")}
            for x in quotes if x.get("symbol") and x.get("quoteType") in
            ("EQUITY", "ETF", "MUTUALFUND", "CURRENCY")][:limit]


def _news(symbol: str, limit: int = 6) -> list[dict]:
    try:
        import yfinance as yf
        items = yf.Ticker(symbol).news or []
    except Exception as e:  # noqa: BLE001
        log.info("news unavailable for %s: %s", symbol, e)
        return []
    out = []
    for it in items[:limit]:
        c = it.get("content", it)          # yfinance ≥0.2.50 nests under "content"
        url = ((c.get("canonicalUrl") or {}).get("url") or c.get("link") or
               (c.get("clickThroughUrl") or {}).get("url") or "")
        out.append({"title": c.get("title", ""), "publisher":
                    (c.get("provider") or {}).get("displayName", c.get("publisher", "")),
                    "date": c.get("pubDate") or c.get("providerPublishTime") or "",
                    "url": url})
    return [n for n in out if n["title"]]


def _series(s, max_points: int = 260) -> list[dict]:
    if s is None or len(s) == 0:
        return []
    step = max(1, len(s) // max_points)
    idx = list(range(0, len(s), step))
    if idx[-1] != len(s) - 1:
        idx.append(len(s) - 1)
    pts = s.iloc[idx]
    return [{"d": ix.strftime("%Y-%m-%d"), "v": round(float(v), 4)} for ix, v in pts.items()]


def dossier(query: str, ledger: Ledger | None = None, use_cache: bool = True) -> dict:
    """Everything a PM needs to decide, in one call."""
    key = query.strip().upper()
    hit = _CACHE.get(key)
    if use_cache and hit and time.time() - hit[0] < CACHE_SECONDS:
        snap = md.Snapshot.from_dict(hit[1]["snapshot"])
        base = hit[1]
    else:
        snap = md.get_any_snapshot(query)
        at = md.asset_type_of(snap)
        hist_sym = (snap.extra or {}).get("underlying", snap.ticker) if at == "option" else snap.ticker
        try:
            h1 = md.get_history(hist_sym, "1y")
            h5 = md.get_history(hist_sym, "5y")
        except Exception:  # noqa: BLE001
            h1 = h5 = None
        divs_by_year: dict[str, float] = {}
        if at in ("stock", "etf"):
            try:
                d = md.get_dividends(snap.ticker)
                for ix, v in d.items():
                    divs_by_year[str(ix.year)] = round(divs_by_year.get(str(ix.year), 0) + float(v), 4)
            except Exception as e:  # noqa: BLE001
                log.info("dividend history unavailable for %s: %s", snap.ticker, e)
        base = {"snapshot": snap.to_dict(), "asset_type": at, "history_1y": _series(h1),
                "history_5y": _series(h5, 300), "dividends_by_year": divs_by_year,
                "news": _news(hist_sym), "fetched_at": time.time()}
        _CACHE[key] = (time.time(), base)

    led = ledger or Ledger()
    fits = []
    for f in rules.score_fit(snap):
        held = led.find_open(f.key, snap.ticker)
        suggested = 0.0
        if f.eligible:
            try:
                suggested = rules.size_position(led, f.key, snap)
            except Exception:  # noqa: BLE001
                suggested = 0.0
        fits.append({"key": f.key, "name": config.PORTFOLIOS[f.key].name,
                     "color": config.PORTFOLIOS[f.key].color, "score": round(f.score, 1),
                     "eligible": f.eligible, "reasons": f.reasons, "blockers": f.blockers,
                     "suggested_amount": suggested,
                     "held": bool(held),
                     "held_value": None if not held else round(position_value(held, None), 2)})
    best = next((f["key"] for f in fits if f["eligible"]), None)
    fs = build_fact_sheet(snap, best or "growth", None, [], None, None)
    return {**base, "fits": fits, "best_fit": best,
            "facts": [{"label": k, "value": v} for k, v in fs.lines
                      if not k.startswith(("Portfolio", "Why it fits"))]}


# ── Optional AI analyst brief ────────────────────────────────────────────────
class AnalystBrief(BaseModel):
    one_liner: str = Field(description="What the business is, in one plain sentence")
    bull_case: list[str] = Field(description="3 bull points, each ≤ 25 words")
    bear_case: list[str] = Field(description="3 bear points, each ≤ 25 words")
    key_questions: list[str] = Field(description="3 questions a PM should answer before buying")
    portfolio_fit: str = Field(description="Which portfolio it fits best and why, ≤ 60 words")


def ai_brief(dossier_data: dict) -> dict:
    """Claude analyst brief, restricted to the dossier's facts."""
    if not (os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN")):
        raise RuntimeError("Set ANTHROPIC_API_KEY to enable AI research briefs")
    import anthropic
    snap = dossier_data["snapshot"]
    facts = "\n".join(f"- {f['label']}: {f['value']}" for f in dossier_data["facts"])
    fits = "\n".join(f"- {f['name']}: score {f['score']}, "
                     f"{'eligible' if f['eligible'] else 'NOT eligible'}; "
                     f"{'; '.join(f['reasons'] + f['blockers'])}"
                     for f in dossier_data["fits"])
    portfolios = "\n".join(f"- {p.name}: {p.objective} Target {p.target_return}."
                           for p in config.PORTFOLIOS.values())
    client = anthropic.Anthropic()
    resp = client.beta.messages.parse(
        model=config.CLAUDE_MODEL,
        max_tokens=4000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "medium"},
        system=("You are a buy-side research analyst briefing a portfolio manager at "
                f"{config.CHANNEL_NAME}. Be balanced and specific. Use only the numbers in the "
                "FACTS list; if something is unknown, say so. No hype, no recommendations "
                "to the public — this is internal research."),
        messages=[{"role": "user", "content":
                   f"Security: {snap['name']} ({snap['ticker']})\n\nPORTFOLIOS:\n{portfolios}\n\n"
                   f"FACTS:\n{facts}\n\nRULES-ENGINE FIT:\n{fits}\n\n"
                   f"BUSINESS SUMMARY:\n{(snap.get('summary') or '')[:2500]}"}],
        output_format=AnalystBrief,
    )
    if resp.stop_reason == "refusal" or resp.parsed_output is None:
        raise RuntimeError("The AI brief could not be generated for this security")
    return resp.parsed_output.model_dump()


def quick_quote(symbols: list[str]) -> dict[str, float | None]:
    return md.get_last_prices(symbols)
