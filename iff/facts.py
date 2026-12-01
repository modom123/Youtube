# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/facts.py
# Created:  2026-12-01 04:45 UTC
# Updated:  2026-12-01 08:30 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Turn a Snapshot + trade + scoreboard into the FACT SHEET — the only
#           numbers the script is allowed to say — plus display formatters.
# ──────────────────────────────────────────────────────────────────────────────
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from iff import config
from iff.market_data import Snapshot, asset_type_of


def money(x: Optional[float], digits: int = 2) -> str:
    if x is None:
        return "n/a"
    ax = abs(x)
    sign = "-" if x < 0 else ""
    if ax >= 1e12:
        return f"{sign}${ax / 1e12:.2f} trillion"
    if ax >= 1e9:
        return f"{sign}${ax / 1e9:.1f} billion"
    if ax >= 1e6:
        return f"{sign}${ax / 1e6:.1f} million"
    return f"{sign}${ax:,.{digits}f}"


def pct(x: Optional[float], digits: int = 1, signed: bool = False) -> str:
    if x is None:
        return "n/a"
    if abs(x) < 0.5 * 10 ** -(digits + 2):
        x = 0.0                                   # avoid "-0.00%"
    return f"{x * 100:+.{digits}f}%" if signed else f"{x * 100:.{digits}f}%"


def num(x: Optional[float], digits: int = 1) -> str:
    return "n/a" if x is None else f"{x:,.{digits}f}"


@dataclass
class FactSheet:
    ticker: str
    name: str
    portfolio_key: str
    lines: list[tuple[str, str]] = field(default_factory=list)   # (label, value)
    context: dict = field(default_factory=dict)

    def add(self, label: str, value: str) -> None:
        if value and value != "n/a":
            self.lines.append((label, value))

    def as_text(self) -> str:
        return "\n".join(f"- {k}: {v}" for k, v in self.lines)

    def values(self) -> list[str]:
        return [v for _, v in self.lines]


def build_fact_sheet(snap: Snapshot, portfolio_key: str, trade: dict | None,
                     scoreboard: list[dict], fit_reasons: list[str] | None = None,
                     pick_number: int | None = None,
                     fx_rates: dict[str, float] | None = None) -> FactSheet:
    spec = config.PORTFOLIOS[portfolio_key]
    at = asset_type_of(snap)
    fs = FactSheet(snap.ticker, snap.name, portfolio_key)
    fs.add("Security", f"{snap.name} ({snap.ticker})")
    fs.add("Type", {"stock": "Stock", "etf": "Fund/ETF", "option": "Listed option",
                    "forex": "Currency pair", "bond": "Corporate bond (high yield)",
                    "commodity": "Commodity (futures price)"}[at])
    fs.add("Price (as of " + snap.as_of[:10] + ")", money(snap.price, 2 if snap.price >= 1 else 4))
    fs.add("Sector", snap.sector)
    fs.add("Industry", snap.industry)
    fs.add("Headquarters country", snap.country)
    if snap.employees:
        fs.add("Employees", f"{snap.employees:,}")
    fs.add("Market cap", money(snap.market_cap))
    fs.add("Total assets (fund)", money(snap.total_assets))
    fs.add("Expense ratio", pct(snap.expense_ratio, 2))
    fs.add("Annual revenue", money(snap.total_revenue))
    fs.add("Revenue growth (yoy)", pct(snap.revenue_growth))
    fs.add("Earnings growth (yoy)", pct(snap.earnings_growth))
    fs.add("Profit margin", pct(snap.profit_margin))
    fs.add("Return on equity", pct(snap.return_on_equity))
    fs.add("Free cash flow", money(snap.free_cash_flow))
    fs.add("Debt-to-equity", num(snap.debt_to_equity, 2) + "x" if snap.debt_to_equity is not None
           else "n/a")
    fs.add("P/E (trailing)", num(snap.trailing_pe))
    fs.add("P/E (forward)", num(snap.forward_pe))
    fs.add("Price-to-book", num(snap.price_to_book))
    fs.add("Dividend yield (trailing 12m)", pct(snap.dividend_yield, 2))
    fs.add("Dividends paid per share (trailing 12m)", money(snap.annual_dividend, 2))
    if snap.pay_frequency != "none":
        fs.add("Dividend frequency", snap.pay_frequency)
    fs.add("Payout ratio", pct(snap.payout_ratio))
    fs.add("5-year dividend growth (per year)", pct(snap.dividend_growth_5y))
    fs.add("Beta (vs. market)", num(snap.beta, 2))
    fs.add("52-week high", money(snap.high_52w))
    fs.add("52-week low", money(snap.low_52w))
    fs.add("1-year total return", pct(snap.return_1y, signed=True))
    fs.add("3-year total return (per year)", pct(snap.return_3y_ann, signed=True))
    fs.add("5-year total return (per year)", pct(snap.return_5y_ann, signed=True))
    fs.add("Volatility (1-yr, annualized)", pct(snap.volatility_1y))
    fs.add("Worst drop from a peak (5-yr)", pct(snap.max_drawdown_5y))
    if snap.analyst_count:
        fs.add("Analyst consensus", f"{snap.analyst_rating} ({snap.analyst_count} analysts)")
        fs.add("Average analyst price target", money(snap.analyst_target))
    x = snap.extra or {}
    if at == "option":
        fs.add("Underlying", f"{x['underlying']} at {money(x['underlying_price'])}")
        fs.add("Contract", f"{x['option_type'].upper()} strike {money(x['strike'])} "
                           f"expiring {x['expiry']}")
        fs.add("Days to expiration", str(x["days_to_expiry"]))
        fs.add("Premium per share (mid)", money(snap.price))
        fs.add("Cost per contract (100 shares)", money(x["cost_per_contract"]))
        fs.add("Breakeven at expiration", money(x["breakeven"]))
        fs.add("Move needed to break even", pct(x.get("move_to_breakeven"), signed=True))
        fs.add("Implied volatility", pct(x.get("implied_volatility")))
        fs.add("Maximum loss", "the premium paid (100% of the option's cost)")
    if at == "forex":
        b, q = x["base"], x["quote"]
        fs.add("Pair", f"{b}/{q}")
        fs.add("Exchange rate", f"{snap.price:,.4f} {q} per {b}")
        if fx_rates and b in fx_rates and q in fx_rates:
            fs.add(f"{b} interest rate", pct(fx_rates[b], 2))
            fs.add(f"{q} interest rate", pct(fx_rates[q], 2))
            fs.add(f"Carry for a long {b}/{q} position (per year)",
                   pct(fx_rates[b] - fx_rates[q], 2, signed=True))
    if at == "commodity":
        fs.add("Quoted per", x.get("unit", ""))
        fs.add("Futures contract", x.get("contract", ""))
    if at == "bond":
        fs.add("Bond price", f"{snap.price:,.2f} (% of face value)")
        fs.add("Coupon", pct(x.get("coupon"), 3))
        fs.add("Maturity", x.get("maturity", ""))
        fs.add("Current yield", pct(x.get("current_yield"), 2))
    # Portfolio decision
    fs.add("Portfolio", f"{spec.name} — target {spec.target_return}")
    fs.add("Portfolio objective", spec.objective)
    if pick_number:
        fs.add("Pick number since launch", f"#{pick_number}")
    if trade:
        fs.add("Amount invested today", money(trade["amount"]))
        unit = {"option": "contracts", "forex": f"{x.get('base', '')} units",
                "bond": "face value ($)",
                "commodity": f"{x.get('unit', 'units')}s"}.get(at, "shares")
        q = trade["quantity"]
        fs.add("Quantity bought", f"{q:,.0f} {unit}" if at in ("option", "forex") or q == int(q)
               else f"{q:,.4f} {unit}")
        fs.add("Purchase price", money(trade["price"], 2 if trade["price"] >= 1 else 4))
        fs.add("Position size (of portfolio)", pct(trade.get("weight"), 1))
        if trade.get("direction") == -1 and at == "forex":
            fs.add("Direction", f"short {x.get('base', '')} / long {x.get('quote', '')}")
        elif trade.get("direction") == -1 and at in ("stock", "etf"):
            fs.add("Direction", "SHORT SALE — profits if the price falls; losses if it rises")
            fs.add("Short-sale proceeds received", money(trade["amount"]))
        if trade.get("direction") == -1 and at == "commodity":
            fs.add("Direction", "SHORT — profits if the price falls")
        if at in ("forex", "commodity") and (trade.get("leverage") or 1) > 1:
            lev = trade["leverage"]
            fs.add("Leverage", f"{lev:g} to 1")
            fs.add("Margin set aside", money(trade["amount"]))
            fs.add("Position size (notional)", money(trade["amount"] * lev))
            fs.add("Gain or loss on a 1% move", money(trade["amount"] * lev * 0.01))
        if trade.get("added_to_existing"):
            fs.add("Note", "adding to an existing position")
    for r in fit_reasons or []:
        fs.lines.append(("Why it fits", r))
    for b in scoreboard:
        fs.add(f"Scoreboard — {b['name']} value", money(b["nav"]))
        fs.add(f"Scoreboard — {b['name']} return since launch", pct(b["return"], 2, signed=True))
        if b.get("benchmark_return") is not None:
            fs.add(f"Scoreboard — {b['name']} benchmark ({b['benchmark_label']})",
                   pct(b["benchmark_return"], 2, signed=True))
        fs.add(f"Scoreboard — {b['name']} positions", f"{b['positions']} of "
                                                       f"{b['min_positions']}–{b['max_positions']}")
        fs.add(f"Scoreboard — {b['name']} income received", money(b["income"]))
    if scoreboard:
        sp = scoreboard[0].get("spy_return")
        ag = scoreboard[0].get("agg_return")
        fs.add("S&P 500 (SPY) since launch", pct(sp, 2, signed=True))
        fs.add("Bond index (AGG) since launch", pct(ag, 2, signed=True))
    fs.context = {"asset_type": at, "portfolio": spec.name, "snapshot": snap.to_dict()}
    return fs
