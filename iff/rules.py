# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/rules.py
# Created:  2026-12-01 04:35 UTC
# Updated:  2026-12-01 04:35 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Portfolio-fit scoring, position sizing, and hard risk limits.
# ──────────────────────────────────────────────────────────────────────────────
"""Rules engine.

* `score_fit()` decides which portfolio a pick belongs in (with reasons).
* `size_position()` computes the dollar amount for a new pick.
* `check_trade()` enforces hard limits before the ledger books a trade.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Optional

from iff import config
from iff.market_data import Snapshot, asset_type_of

if TYPE_CHECKING:  # pragma: no cover
    from iff.ledger import Ledger


class RuleViolation(ValueError):
    pass


@dataclass
class Fit:
    key: str
    score: float
    reasons: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)

    @property
    def eligible(self) -> bool:
        return not self.blockers


def _pct(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{x * 100:.1f}%"


def score_fit(snap: Snapshot) -> list[Fit]:
    """Score the snapshot against every portfolio. Highest eligible score wins."""
    at = asset_type_of(snap)
    y = snap.dividend_yield or 0.0
    g = snap.revenue_growth if snap.revenue_growth is not None else snap.earnings_growth
    beta = snap.beta
    fits: list[Fit] = []
    for key, spec in config.PORTFOLIOS.items():
        f = Fit(key, 0.0)
        if at not in spec.allowed_assets:
            f.blockers.append(f"{at} not allowed in {spec.name}")
            fits.append(f)
            continue
        r = spec.fit_rules
        if key == "income":
            if y >= r["min_yield"]:
                f.score += 40 + min(30, (y - r["min_yield"]) * 600)
                f.reasons.append(f"yield {_pct(y)} ≥ {_pct(r['min_yield'])}")
            else:
                f.score -= 30
                f.reasons.append(f"yield {_pct(y)} below income floor")
            if snap.pay_frequency == "monthly":
                f.score += 15
                f.reasons.append("pays monthly")
            if beta is not None and beta <= r["max_beta"]:
                f.score += 10
                f.reasons.append(f"beta {beta:.2f} (calmer than market)")
            if snap.payout_ratio and snap.payout_ratio > 1.0 and snap.sector != "Real Estate":
                f.score -= 15
                f.reasons.append(f"payout ratio {_pct(snap.payout_ratio)} — dividend at risk")
        elif key == "growth_income":
            if r["min_yield"] <= y <= r["max_yield"]:
                f.score += 30
                f.reasons.append(f"yield {_pct(y)} in the sweet spot")
            if (snap.dividend_growth_5y or 0) >= 0.05:
                f.score += 25
                f.reasons.append(f"5-yr dividend growth {_pct(snap.dividend_growth_5y)}")
            if g is not None and g >= r["min_growth"]:
                f.score += 20
                f.reasons.append(f"revenue growth {_pct(g)}")
            if y == 0:
                f.score -= 25
        elif key == "growth":
            if g is not None and g >= r["min_growth"]:
                f.score += 40 + min(25, (g - r["min_growth"]) * 100)
                f.reasons.append(f"revenue growth {_pct(g)}")
            elif g is not None:
                f.score -= 10
            if y <= r["max_yield"]:
                f.score += 10
            if (snap.return_on_equity or 0) > 0.15:
                f.score += 10
                f.reasons.append(f"ROE {_pct(snap.return_on_equity)}")
        elif key == "aggressive":
            if at in ("option", "forex"):
                f.score += 100
                f.reasons.append(f"{at} positions live only in Aggressive Growth")
            else:
                if g is not None and g >= r["min_growth"]:
                    f.score += 35 + min(25, (g - r["min_growth"]) * 80)
                    f.reasons.append(f"hyper-growth {_pct(g)}")
                if beta is not None and beta >= r["min_beta"]:
                    f.score += 15
                    f.reasons.append(f"high beta {beta:.2f}")
                if y > r["max_yield"]:
                    f.score -= 20
        if snap.quote_type == "ETF" and key != "aggressive":
            f.score += 5
        fits.append(f)
    fits.sort(key=lambda x: (x.eligible, x.score), reverse=True)
    return fits


def best_portfolio(snap: Snapshot) -> Fit:
    fits = [f for f in score_fit(snap) if f.eligible]
    if not fits:
        raise RuleViolation(f"{snap.ticker} is not eligible for any portfolio")
    return fits[0]


# ── Sizing ────────────────────────────────────────────────────────────────────
def size_position(ledger: "Ledger", key: str, snap: Snapshot, tag: str = "core") -> float:
    """Dollar amount for a new pick (or add-on), respecting cash and caps."""
    spec = config.PORTFOLIOS[key]
    nav = ledger.nav(key)
    cash = ledger.portfolio(key)["cash"]
    at = asset_type_of(snap)
    lim = spec.risk_limits
    if at == "option":
        target = nav * lim.get("option_position_max", 0.02)
    elif at == "forex":
        target = nav * min(lim.get("forex_position_max", 0.10), 0.05)
    elif tag == "special_situation":
        target = nav * min(spec.position_weight, lim.get("special_situation_max", 0.05))
    else:
        target = nav * spec.position_weight
    existing = ledger.find_open(key, snap.ticker)
    if existing:
        from iff.ledger import position_value
        room = nav * spec.max_position_weight - position_value(existing, None)
        target = min(target, max(room, 0))
    return round(max(0.0, min(target, cash)), 2)


# ── Hard limits ───────────────────────────────────────────────────────────────
def check_trade(ledger: "Ledger", key: str, *, asset_type: str, cost: float, sector: str,
                tag: str, existing: Optional[dict], option: Optional[dict],
                direction: int) -> None:
    from datetime import date

    from iff.ledger import position_value
    spec = config.PORTFOLIOS[key]
    lim = spec.risk_limits
    if asset_type not in spec.allowed_assets:
        raise RuleViolation(f"{asset_type} positions are not allowed in {spec.name}")
    nav = ledger.nav(key)
    held = ledger.open_positions(key)
    if not existing and len(held) >= spec.max_positions:
        raise RuleViolation(f"{spec.name} already holds the maximum {spec.max_positions} positions")
    current = position_value(existing, None) if existing else 0.0
    if (current + cost) > nav * spec.max_position_weight + 0.01:
        raise RuleViolation(f"Position would be {((current + cost) / nav):.1%} of NAV; "
                            f"cap is {spec.max_position_weight:.0%}")
    if sector and asset_type in ("stock", "etf"):
        sector_val = sum(position_value(p, None) for p in held
                         if p["sector"] == sector and p["asset_type"] in ("stock", "etf"))
        if sector_val + cost > nav * spec.sector_cap + 0.01:
            raise RuleViolation(f"{sector} would exceed the {spec.sector_cap:.0%} sector cap")
    if asset_type == "option":
        if not option or option.get("option_type") not in ("call", "put"):
            raise RuleViolation("Only LONG calls or puts are allowed")
        dte = (date.fromisoformat(option["expiry"]) - date.today()).days
        if dte < lim.get("option_min_days", 21):
            raise RuleViolation(f"Option expires in {dte} days; minimum is "
                                f"{lim.get('option_min_days', 21)}")
        if cost > nav * lim.get("option_position_max", 0.02) + 0.01:
            raise RuleViolation(f"Option premium ${cost:,.0f} exceeds "
                                f"{lim.get('option_position_max', 0.02):.0%} of NAV")
        total = sum(p["cost_basis"] for p in held if p["asset_type"] == "option")
        if total + cost > nav * lim.get("option_total_max", 0.25) + 0.01:
            raise RuleViolation("Total option premium would exceed the portfolio limit")
    if asset_type == "forex":
        if direction not in (1, -1):
            raise RuleViolation("Forex direction must be +1 (long base) or -1 (short base)")
        if current + cost > nav * lim.get("forex_position_max", 0.10) + 0.01:
            raise RuleViolation("Forex notional exceeds the per-pair limit")
        total = sum(p["quantity"] for p in held if p["asset_type"] == "forex")
        if total + cost > nav * lim.get("forex_total_max", 0.30) + 0.01:
            raise RuleViolation("Total forex notional would exceed the portfolio limit")
    if tag == "special_situation":
        cap = lim.get("special_situation_max", spec.position_weight)
        if current + cost > nav * cap + 0.01:
            raise RuleViolation(f"Special situations are capped at {cap:.0%} each")
