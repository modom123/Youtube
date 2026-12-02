# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/rules.py
# Created:  2026-12-01 04:35 UTC
# Updated:  2026-12-01 08:00 UTC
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
from datetime import UTC
from typing import TYPE_CHECKING

from iff import config
from iff.market_data import Snapshot, asset_type_of, is_commodity_fund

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


def _names_where(flag: str) -> str:
    return " and ".join(s.name for s in config.PORTFOLIOS.values() if getattr(s, flag))


def _pct(x: float | None) -> str:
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
        if is_commodity_fund(snap) and not spec.allow_commodity_funds:
            f.blockers.append("commodity funds are allowed only in " + _names_where(
                "allow_commodity_funds"))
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
            if at in ("option", "forex", "bond", "commodity"):
                f.score += 100
                f.reasons.append(f"{at} positions live only in {spec.name}")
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
def size_position(ledger: Ledger, key: str, snap: Snapshot, tag: str = "core",
                  direction: int = 1, leverage: float = 1.0) -> float:
    """Dollar amount for a new pick or add-on (FX: the margin), within cash and caps."""
    from iff.ledger import exposure
    spec = config.PORTFOLIOS[key]
    nav = ledger.nav(key)
    cash = ledger.portfolio(key)["cash"]
    at = asset_type_of(snap)
    lim = spec.risk_limits
    def suggest(name: str, fallback: float) -> float:
        """Default offered size: the *_suggest value, never above the hard cap."""
        cap = lim.get(f"{name}_max" if name == "special_situation" else f"{name}_position_max",
                      fallback)
        return min(lim.get(f"{name}_suggest", fallback), cap)

    if at == "option":
        target = nav * suggest("option", 0.02)
    elif at == "forex":
        lev = max(1.0, float(leverage or 1))
        target = min(nav * min(lim.get("forex_suggest", 0.03), lim.get("forex_margin_max", 0.03)),
                     nav * lim.get("forex_position_max", 0.30) / lev)
    elif at == "commodity":
        lev = max(1.0, float(leverage or 1))
        target = min(nav * lim.get("commodity_margin_max", 0.03),
                     nav * lim.get("commodity_position_max", 0.15) / lev)
    elif at == "bond":
        target = nav * suggest("bond", spec.position_weight)
    elif direction == -1:
        target = nav * suggest("short", 0.03)
    elif tag == "ipo":
        target = nav * lim.get("ipo_position_max", spec.position_weight)
    elif tag == "special_situation":
        target = nav * min(spec.position_weight, suggest("special_situation", 0.05))
    else:
        target = nav * spec.position_weight
    existing = ledger.find_open(key, snap.ticker)
    if existing:
        cap = nav * (lim.get("forex_margin_max", 0.03) if at == "forex"
                     else lim.get("commodity_margin_max", 0.03) if at == "commodity"
                     else lim.get("short_position_max", 0.03) if direction == -1
                     else spec.max_position_weight)
        cur = existing["cost_basis"] if at in ("forex", "commodity") else exposure(existing)
        target = min(target, max(cap - cur, 0))
    if direction == -1 and at in ("stock", "etf"):
        return round(max(0.0, target), 2)          # shorts raise cash; no cash needed
    return round(max(0.0, min(target, cash)), 2)


# ── Hard limits ───────────────────────────────────────────────────────────────
def check_trade(ledger: Ledger, key: str, *, asset_type: str, cost: float, sector: str,
                tag: str, existing: dict | None, option: dict | None,
                direction: int, leverage: float = 1.0) -> None:
    """cost = USD exposure for equities/options/bonds, MARGIN for forex."""
    from datetime import date, datetime

    from iff.ledger import exposure
    spec = config.PORTFOLIOS[key]
    lim = spec.risk_limits
    if asset_type not in spec.allowed_assets:
        raise RuleViolation(f"{asset_type} positions are not allowed in {spec.name}")
    short = direction == -1 and asset_type in ("stock", "etf")
    if short and not spec.allow_short:
        raise RuleViolation(f"Short sales are not allowed in {spec.name}")
    nav = ledger.nav(key)
    held = ledger.open_positions(key)
    if not existing and len(held) >= spec.max_positions:
        raise RuleViolation(f"{spec.name} already holds the maximum {spec.max_positions} positions")
    current = exposure(existing) if existing else 0.0

    if sector and "commodit" in sector.lower() and asset_type in ("etf", "stock") and \
            not spec.allow_commodity_funds:
        raise RuleViolation("Commodity funds are allowed only in " +
                            _names_where("allow_commodity_funds"))

    if asset_type in ("forex", "commodity"):
        pre = "forex" if asset_type == "forex" else "commodity"
        label = "FX" if asset_type == "forex" else "Commodity"
        lev = float(leverage or 1)
        max_lev = lim.get(f"{pre}_max_leverage", 1.0)
        if lev > max_lev + 1e-9:
            raise RuleViolation(f"Leverage {lev:g}x exceeds the {max_lev:g}x maximum")
        notional = cost * lev
        margin_now = existing["cost_basis"] if existing else 0.0
        if margin_now + cost > nav * lim.get(f"{pre}_margin_max", 1.0) + 0.01:
            raise RuleViolation(f"{label} margin would be {(margin_now + cost) / nav:.1%} of NAV; "
                                f"cap is {lim.get(f'{pre}_margin_max', 1.0):.0%} per position")
        if current + notional > nav * lim.get(f"{pre}_position_max", 0.10) + 0.01:
            raise RuleViolation(f"{label} notional would be {(current + notional) / nav:.0%} of "
                                f"NAV; cap is {lim.get(f'{pre}_position_max', 0.10):.0%}")
        total = sum(exposure(p) for p in held if p["asset_type"] == asset_type)
        if total + notional > nav * lim.get(f"{pre}_total_max", 0.30) + 0.01:
            raise RuleViolation(f"Gross {label} notional would exceed the portfolio limit "
                                f"({lim.get(f'{pre}_total_max', 0.30):.0%} of NAV)")
        return

    if short:
        if current + cost > nav * lim.get("short_position_max", 0.03) + 0.01:
            raise RuleViolation(f"Short would be {(current + cost) / nav:.1%} of NAV; cap is "
                                f"{lim.get('short_position_max', 0.03):.0%}")
        gross = sum(exposure(p) for p in held if p["asset_type"] in ("stock", "etf")
                    and (p.get("direction") or 1) == -1)
        if gross + cost > nav * lim.get("short_total_max", 0.25) + 0.01:
            raise RuleViolation("Gross short exposure would exceed "
                                f"{lim.get('short_total_max', 0.25):.0%} of NAV")
    elif (current + cost) > nav * spec.max_position_weight + 0.01 and asset_type != "option":
        raise RuleViolation(f"Position would be {((current + cost) / nav):.1%} of NAV; "
                            f"cap is {spec.max_position_weight:.0%}")

    if sector and asset_type in ("stock", "etf") and not short:
        sector_val = sum(exposure(p) for p in held if p["sector"] == sector and
                         p["asset_type"] in ("stock", "etf") and (p.get("direction") or 1) == 1)
        if sector_val + cost > nav * spec.sector_cap + 0.01:
            raise RuleViolation(f"{sector} would exceed the {spec.sector_cap:.0%} sector cap")
    if asset_type == "option":
        if not option or option.get("option_type") not in ("call", "put"):
            raise RuleViolation("Only LONG calls or puts are allowed")
        dte = (date.fromisoformat(option["expiry"]) - datetime.now(UTC).date()).days
        if dte < lim.get("option_min_days", 21):
            raise RuleViolation(f"Option expires in {dte} days; minimum is "
                                f"{lim.get('option_min_days', 21)}")
        if cost > nav * lim.get("option_position_max", 0.02) + 0.01:
            raise RuleViolation(f"Option premium ${cost:,.0f} exceeds "
                                f"{lim.get('option_position_max', 0.02):.0%} of NAV")
        total = sum(p["cost_basis"] for p in held if p["asset_type"] == "option")
        if total + cost > nav * lim.get("option_total_max", 0.25) + 0.01:
            raise RuleViolation("Total option premium would exceed the portfolio limit")
    if asset_type == "bond":
        if current + cost > nav * lim.get("bond_position_max", 0.05) + 0.01:
            raise RuleViolation(f"Bond position cap is {lim.get('bond_position_max', 0.05):.0%} "
                                "of NAV")
        total = sum(exposure(p) for p in held if p["asset_type"] == "bond")
        if total + cost > nav * lim.get("bond_total_max", 0.30) + 0.01:
            raise RuleViolation("Total bond exposure would exceed the portfolio limit")
    if tag == "special_situation":
        cap = lim.get("special_situation_max", spec.position_weight)
        if current + cost > nav * cap + 0.01:
            raise RuleViolation(f"Special situations are capped at {cap:.0%} each")
    if tag == "ipo":
        cap = lim.get("ipo_position_max", spec.position_weight)
        if current + cost > nav * cap + 0.01:
            raise RuleViolation(f"IPO positions are capped at {cap:.0%} each")
