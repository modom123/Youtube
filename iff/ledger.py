# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/ledger.py
# Created:  2026-12-01 04:25 UTC
# Updated:  2026-12-01 09:20 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  SQLite portfolio ledger: long/short equities, options, forex
#           (incl. crosses with carry), bonds (coupons, maturity), IPOs, cash
#           interest, daily auto mark-to-market, benchmarks, P&L attribution.
# ──────────────────────────────────────────────────────────────────────────────
"""Portfolio ledger with automatic daily updates.

`mark()` is the auto-updater. Run it once a day (cron / scheduler) and it:
  1. settles expired options (intrinsic value) and matured bonds (par),
  2. prices every open position and the FX rates needed to value it in USD,
  3. credits dividends to longs / charges dividends to shorts,
  4. accrues FX carry, short borrow fees and bond coupons, per position,
  5. accrues T-bill interest on free cash (not short-sale collateral),
  6. values each portfolio's blended S&P 500 / bond benchmark,
  7. writes one NAV row per portfolio per day (idempotent).

Accounting model (all values in USD)
* stock/etf long:  value =  qty × price          cash −= cost on open
* stock/etf short: value = −qty × price          cash += proceeds on open, but the
                   proceeds plus SHORT_MARGIN_REQUIREMENT × market value are locked
                   as collateral (see cash_breakdown); only free cash can be spent
                   or earn T-bill interest
* option (long):   value =  contracts × price × 100
* forex:           value =  margin + dir × units × (price − entry) × quoteUSD
                   margin = units × baseUSD / leverage (1×–10×) set aside on open;
                   auto stop-out when losses reach forex_stop_out of the margin
* commodity:       value =  margin + dir × units × (price − entry)   (futures, ≤5×)
* bond:            value =  face × price / 100   (price quoted as % of par)
Income (cash_events): dividend, short_dividend(−), fx_carry(±), borrow_fee(−),
coupon, interest. Capital P&L = unrealized + realized. Total = capital + income.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Protocol

from iff import config

log = logging.getLogger("iff.ledger")

INCOME_KINDS = ("dividend", "short_dividend", "fx_carry", "borrow_fee", "coupon", "interest")

SCHEMA = """
CREATE TABLE IF NOT EXISTS portfolios (
    key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    inception TEXT NOT NULL,
    starting_capital REAL NOT NULL,
    cash REAL NOT NULL,
    last_interest_date TEXT
);
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    portfolio TEXT NOT NULL REFERENCES portfolios(key),
    symbol TEXT NOT NULL,
    name TEXT,
    asset_type TEXT NOT NULL,          -- stock | etf | option | forex | bond
    sector TEXT,
    tag TEXT DEFAULT 'core',           -- core | special_situation | ipo
    quantity REAL NOT NULL,            -- shares | contracts | base-ccy units | bond face $
    cost_basis REAL NOT NULL,          -- USD paid (long) / received (short) / collateral (fx)
    entry_price REAL NOT NULL,         -- average entry
    direction INTEGER DEFAULT 1,       -- +1 long, -1 short
    multiplier REAL DEFAULT 1,
    underlying TEXT, option_type TEXT, strike REAL, expiry TEXT,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    last_price REAL, last_priced_at TEXT,
    thesis TEXT
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    portfolio TEXT NOT NULL, position_id INTEGER, trade_date TEXT NOT NULL,
    side TEXT NOT NULL,                -- buy | short | sell | cover | expire | mature
    symbol TEXT NOT NULL, quantity REAL NOT NULL, price REAL NOT NULL,
    amount REAL NOT NULL, note TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cash_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    portfolio TEXT NOT NULL, event_date TEXT NOT NULL,
    kind TEXT NOT NULL,                -- see INCOME_KINDS, plus deposit
    symbol TEXT, position_id INTEGER, amount REAL NOT NULL, note TEXT,
    UNIQUE(kind, position_id, event_date)
);
CREATE TABLE IF NOT EXISTS nav_history (
    portfolio TEXT NOT NULL, nav_date TEXT NOT NULL,
    cash REAL NOT NULL, invested REAL NOT NULL, nav REAL NOT NULL,
    income_to_date REAL NOT NULL, positions INTEGER NOT NULL,
    benchmark_nav REAL, spy_nav REAL, agg_nav REAL,
    PRIMARY KEY (portfolio, nav_date)
);
CREATE TABLE IF NOT EXISTS benchmark_base (
    symbol TEXT PRIMARY KEY, base_date TEXT NOT NULL, base_price REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS fx_rates (
    currency TEXT PRIMARY KEY, rate REAL NOT NULL, updated_at TEXT NOT NULL, source TEXT
);
"""

# Columns added after v1 — migrated in place on existing databases.
POSITION_MIGRATIONS = {
    "base_ccy": "TEXT", "quote_ccy": "TEXT", "base_usd": "REAL", "quote_usd": "REAL",
    "borrow_rate": "REAL", "coupon": "REAL", "maturity": "TEXT",
    "price_source": "TEXT DEFAULT 'market'", "last_accrual_date": "TEXT",
    "realized_pl": "REAL DEFAULT 0", "leverage": "REAL DEFAULT 1",
    "reasons": "TEXT",              # JSON list: the 3 reasons behind the latest buy
}


# ── Market feed (injectable for tests) ────────────────────────────────────────
class MarketFeed(Protocol):
    def last_prices(self, symbols: list[str]) -> dict[str, float]: ...
    def dividends(self, symbol: str) -> dict[str, float]: ...      # {YYYY-MM-DD: $/share}
    def total_return_ratio(self, symbol: str, base_day: date, day: date) -> float | None: ...
    def cash_yield(self) -> float: ...


class YahooFeed:
    """Default feed backed by yfinance."""

    def last_prices(self, symbols):
        from iff import market_data as md
        return md.get_last_prices(symbols)

    def dividends(self, symbol):
        from iff import market_data as md
        d = md.get_dividends(symbol)
        return {ix.strftime("%Y-%m-%d"): float(v) for ix, v in d.items()}

    def total_return_ratio(self, symbol, base_day, day):
        """adj(day) / adj(base_day) from ONE fresh series (dividend-adjusted).

        Yahoo back-adjusts history after each dividend, so both ends must come
        from the same download or the dividend is lost.
        """
        from iff import market_data as md
        years = max(1, (day - base_day).days // 365 + 1)
        s = md.get_history(symbol, f"{min(years, 10)}y" if years > 1 else "1y", adjusted=True)
        a, b = s[s.index.date <= base_day], s[s.index.date <= day]
        if a.empty or b.empty:
            return None
        return float(b.iloc[-1]) / float(a.iloc[-1])

    def cash_yield(self):
        from iff import market_data as md
        return md.get_cash_yield()


class LedgerError(RuntimeError):
    pass


# ── Valuation helpers ─────────────────────────────────────────────────────────
def fx_ccys(pos: dict) -> tuple[str, str]:
    b, q = pos.get("base_ccy"), pos.get("quote_ccy")
    if b and q:
        return b, q
    s = pos["symbol"].replace("=X", "")
    return s[:3], s[3:6]


def fx_quote_usd(pos: dict, price: float) -> float:
    """USD value of one unit of the quote currency."""
    base, quote = fx_ccys(pos)
    if quote == "USD":
        return 1.0
    if base == "USD":
        return 1.0 / price
    if pos.get("quote_usd"):
        return float(pos["quote_usd"])
    if pos.get("base_usd"):
        return float(pos["base_usd"]) / price
    raise LedgerError(f"No USD conversion rate for {pos['symbol']}")


def position_value(pos: dict, price: float | None) -> float:
    """Market value in USD (negative for shorts: it's a liability)."""
    if price is None:
        price = pos.get("last_price") or pos["entry_price"]
    at = pos["asset_type"]
    d = pos.get("direction") or 1
    if at == "option":
        return pos["quantity"] * price * (pos.get("multiplier") or 100)
    if at == "forex":
        return pos["cost_basis"] + d * pos["quantity"] * (price - pos["entry_price"]) * \
            fx_quote_usd(pos, price)
    if at == "commodity":
        return pos["cost_basis"] + d * pos["quantity"] * (price - pos["entry_price"])
    if at == "bond":
        return pos["quantity"] * price / 100.0
    return d * pos["quantity"] * price


def unrealized_pl(pos: dict, price: float | None = None) -> float:
    mv = position_value(pos, price)
    if pos["asset_type"] in ("stock", "etf") and (pos.get("direction") or 1) == -1:
        return pos["cost_basis"] + mv          # proceeds received − cost to cover
    return mv - pos["cost_basis"]


def exposure(pos: dict) -> float:
    """Gross USD exposure (positive) used by the risk limits (FX = full notional)."""
    if pos["asset_type"] in ("forex", "commodity"):
        return pos["cost_basis"] * (pos.get("leverage") or 1)
    return abs(position_value(pos, None))


def option_intrinsic(option_type: str, strike: float, underlying_price: float) -> float:
    if option_type == "call":
        return max(0.0, underlying_price - strike)
    return max(0.0, strike - underlying_price)


def _floor(x: float, digits: int) -> float:
    """Round DOWN so a sized order never exceeds the cash/limit it was sized to."""
    import math
    f = 10 ** digits
    return math.floor(x * f + 1e-9) / f


def _today() -> date:
    return datetime.now(UTC).date()


def _iso(d: date | datetime | str) -> str:
    if isinstance(d, str):
        return d[:10]
    if isinstance(d, datetime):
        return d.date().isoformat()
    return d.isoformat()


@dataclass
class TradeResult:
    position_id: int
    portfolio: str
    symbol: str
    quantity: float
    price: float
    amount: float            # USD exposure (cost / proceeds / collateral)
    added_to_existing: bool
    cash_delta: float = 0.0


@dataclass
class SellResult:
    symbol: str
    quantity: float
    price: float
    cash_delta: float        # + money in (sell long), − money out (cover short)
    realized: float
    side: str
    closed: bool


class Ledger:
    def __init__(self, db_path: Path | str | None = None, feed: MarketFeed | None = None):
        self.db_path = Path(db_path or config.DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.feed: MarketFeed = feed or YahooFeed()
        with self._conn() as c:
            c.executescript(SCHEMA)
            have = {r["name"] for r in c.execute("PRAGMA table_info(positions)")}
            for col, typ in POSITION_MIGRATIONS.items():
                if col not in have:
                    c.execute(f"ALTER TABLE positions ADD COLUMN {col} {typ}")

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ── Setup ────────────────────────────────────────────────────────────────
    def init_portfolios(self, inception: date | None = None,
                        capital: float = config.STARTING_CAPITAL) -> list[str]:
        """Create any missing portfolios and record the benchmark base date."""
        inception = inception or config.INCEPTION_DATE
        created = []
        with self._conn() as c:
            for key, spec in config.PORTFOLIOS.items():
                if c.execute("SELECT 1 FROM portfolios WHERE key=?", (key,)).fetchone():
                    continue
                c.execute("INSERT INTO portfolios(key,name,inception,starting_capital,cash,"
                          "last_interest_date) VALUES (?,?,?,?,?,?)",
                          (key, spec.name, _iso(inception), capital, capital, _iso(inception)))
                c.execute("INSERT INTO cash_events(portfolio,event_date,kind,amount,note) "
                          "VALUES (?,?,?,?,?)", (key, _iso(inception), "deposit", capital,
                                                 "Initial capital"))
                created.append(key)
            base_day = inception - timedelta(days=1)
            for sym in config.BENCHMARKS:
                c.execute("INSERT OR IGNORE INTO benchmark_base VALUES (?,?,?)",
                          (sym, _iso(base_day), 0.0))
        return created

    # ── FX policy rates (for carry) ──────────────────────────────────────────
    def fx_rates(self) -> dict[str, dict]:
        out = {c: {"rate": r, "updated_at": None, "source": "default (verify)"}
               for c, r in config.FX_POLICY_RATES.items()}
        with self._conn() as c:
            for r in c.execute("SELECT * FROM fx_rates"):
                out[r["currency"]] = {"rate": r["rate"], "updated_at": r["updated_at"],
                                      "source": r["source"] or "manual"}
        return out

    def set_fx_rate(self, currency: str, rate: float, source: str = "manual") -> None:
        ccy = currency.upper()
        if ccy not in config.FX_CURRENCIES:
            raise LedgerError(f"Unknown currency {ccy}")
        if not -0.05 <= rate <= 1.0:
            raise LedgerError("Rate must be a decimal, e.g. 0.036 for 3.6%")
        with self._conn() as c:
            c.execute("INSERT OR REPLACE INTO fx_rates VALUES (?,?,?,?)",
                      (ccy, rate, datetime.now(UTC).isoformat(timespec="seconds"),
                       source))

    def carry_rate(self, base: str, quote: str) -> float | None:
        """Annual carry for LONG base/quote: r(base) − r(quote)."""
        rates = self.fx_rates()
        if base not in rates or quote not in rates:
            return None
        return rates[base]["rate"] - rates[quote]["rate"]

    # ── Queries ──────────────────────────────────────────────────────────────
    def portfolio(self, key: str) -> dict:
        with self._conn() as c:
            r = c.execute("SELECT * FROM portfolios WHERE key=?", (key,)).fetchone()
        if not r:
            raise LedgerError(f"Unknown portfolio {key!r}. Run `python -m iff init` first.")
        return dict(r)

    def open_positions(self, key: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM positions WHERE status='open'", []
        if key:
            q += " AND portfolio=?"
            args.append(key)
        with self._conn() as c:
            return [dict(r) for r in c.execute(q + " ORDER BY opened_at, id", args)]

    def find_open(self, key: str, symbol: str) -> dict | None:
        with self._conn() as c:
            r = c.execute("SELECT * FROM positions WHERE portfolio=? AND symbol=? AND "
                          "status='open'", (key, symbol.upper())).fetchone()
        return dict(r) if r else None

    def position(self, position_id: int) -> dict:
        with self._conn() as c:
            r = c.execute("SELECT * FROM positions WHERE id=?", (position_id,)).fetchone()
        if not r:
            raise LedgerError(f"No position #{position_id}")
        return dict(r)

    def nav(self, key: str) -> float:
        p = self.portfolio(key)
        return p["cash"] + sum(position_value(x, None) for x in self.open_positions(key))

    def cash_breakdown(self, key: str) -> dict:
        """Where the portfolio's cash is.

        total       — cash balance on the books (includes short-sale proceeds)
        short_proceeds_held — collateral = current market value of open shorts
        short_margin_held   — extra margin from our own cash (Reg T, 50% default)
        free        — what can be spent on new positions and earns T-bill interest
        """
        p = self.portfolio(key)
        nav = self.nav(key)
        short_mv = sum(-position_value(x, None) for x in self.open_positions(key)
                       if (x.get("direction") or 1) == -1 and x["asset_type"] in ("stock", "etf"))
        short_mv = max(short_mv, 0.0)
        proceeds_held = short_mv
        margin_held = short_mv * config.SHORT_MARGIN_REQUIREMENT
        free = p["cash"] - proceeds_held - margin_held
        pct = (lambda v: v / nav if nav else 0.0)
        return {"total": round(p["cash"], 2),
                "short_market_value": round(short_mv, 2),
                "short_proceeds_held": round(proceeds_held, 2),
                "short_margin_held": round(margin_held, 2),
                "collateral_total": round(proceeds_held + margin_held, 2),
                "margin_requirement": config.SHORT_MARGIN_REQUIREMENT,
                "free": round(free, 2),
                "free_pct": pct(free), "total_pct": pct(p["cash"]),
                "margin_call": free < -0.01}

    def sector_breakdown(self, key: str) -> list[dict]:
        """Weight of the portfolio by sector (long, short, net), plus free cash and
        short-sale collateral, so every dollar of NAV is accounted for."""
        nav = self.nav(key)
        labels = {"forex": "Currencies (FX margin)", "commodity": "Commodities (futures margin)",
                  "bond": "Bonds", "option": "Options"}
        rows: dict[str, dict] = {}
        for h in self.holdings(key):
            sec = (h.get("sector") or "").strip() or labels.get(h["asset_type"]) or "Unclassified"
            r = rows.setdefault(sec, {"sector": sec, "long": 0.0, "short": 0.0, "count": 0})
            mv = h["market_value"]
            if h["side"] == "short" and h["asset_type"] in ("stock", "etf"):
                r["short"] += mv            # negative: a liability
            else:
                r["long"] += mv
            r["count"] += 1
        out = []
        for r in rows.values():
            net = r["long"] + r["short"]
            out.append({**r, "long": round(r["long"], 2), "short": round(r["short"], 2),
                        "net": round(net, 2), "gross": round(r["long"] - r["short"], 2),
                        "weight": net / nav if nav else 0.0,
                        "long_weight": r["long"] / nav if nav else 0.0,
                        "short_weight": r["short"] / nav if nav else 0.0, "kind": "sector"})
        out.sort(key=lambda r: -abs(r["net"]))
        cb = self.cash_breakdown(key)
        if cb["collateral_total"]:
            out.append({"sector": "Short-sale collateral (locked)", "kind": "collateral",
                        "long": cb["collateral_total"], "short": 0.0, "net": cb["collateral_total"],
                        "gross": cb["collateral_total"], "count": 0,
                        "weight": cb["collateral_total"] / nav if nav else 0.0,
                        "long_weight": cb["collateral_total"] / nav if nav else 0.0, "short_weight": 0.0})
        out.append({"sector": "Cash (free)", "kind": "cash", "long": cb["free"], "short": 0.0,
                    "net": cb["free"], "gross": cb["free"], "count": 0, "weight": cb["free_pct"],
                    "long_weight": cb["free_pct"], "short_weight": 0.0})
        return out

    def position_income(self, position_id: int) -> dict[str, float]:
        with self._conn() as c:
            rows = c.execute("SELECT kind, SUM(amount) s FROM cash_events WHERE position_id=? "
                             "GROUP BY kind", (position_id,)).fetchall()
        return {r["kind"]: round(float(r["s"]), 2) for r in rows}

    def holdings(self, key: str) -> list[dict]:
        nav = self.nav(key)
        out = []
        for pos in self.open_positions(key):
            try:
                pos["reasons"] = json.loads(pos.get("reasons") or "[]")
            except ValueError:
                pos["reasons"] = []
            mv = position_value(pos, None)
            upl = unrealized_pl(pos)
            inc = self.position_income(pos["id"])
            income = sum(inc.values())
            base = pos["cost_basis"] or 1
            out.append({**pos, "market_value": mv, "weight": mv / nav if nav else 0,
                        "exposure": exposure(pos), "unrealized": upl,
                        "unrealized_pct": upl / base if pos["cost_basis"] else 0,
                        "income": income, "income_detail": inc,
                        "capital_pl": upl + (pos.get("realized_pl") or 0),
                        "total_pl": upl + (pos.get("realized_pl") or 0) + income,
                        "side": "short" if (pos.get("direction") or 1) == -1 and
                        pos["asset_type"] in ("stock", "etf", "forex", "commodity")
                        else "long"})
        return out

    def position_report(self, key: str, symbol: str) -> dict:
        """Full P&L attribution for one position (open, or most recent closed)."""
        with self._conn() as c:
            r = c.execute("SELECT * FROM positions WHERE portfolio=? AND symbol=? "
                          "ORDER BY (status='open') DESC, id DESC LIMIT 1",
                          (key, symbol.upper())).fetchone()
            if not r:
                raise LedgerError(f"No {symbol.upper()} position in {key}")
            pos = dict(r)
            trades = [dict(t) for t in c.execute(
                "SELECT * FROM trades WHERE position_id=? ORDER BY id", (pos["id"],))]
            events = [dict(e) for e in c.execute(
                "SELECT * FROM cash_events WHERE position_id=? ORDER BY event_date, id",
                (pos["id"],))]
        try:
            pos["reasons"] = json.loads(pos.get("reasons") or "[]")
        except ValueError:
            pos["reasons"] = []
        is_open = pos["status"] == "open"
        upl = unrealized_pl(pos) if is_open else 0.0
        inc = self.position_income(pos["id"])
        income = sum(inc.values())
        realized = pos.get("realized_pl") or 0.0
        out = {"position": pos, "open": is_open,
               "market_value": position_value(pos, None) if is_open else 0.0,
               "unrealized": upl, "realized": realized, "capital_pl": upl + realized,
               "income": income, "income_detail": inc, "total_pl": upl + realized + income,
               "trades": trades, "cash_events": events}
        if pos["asset_type"] == "commodity":
            out["margin"] = {"leverage": pos.get("leverage") or 1, "margin": pos["cost_basis"],
                             "notional_usd": exposure(pos), "units": pos["quantity"]}
        if pos["asset_type"] == "forex":
            b, q = fx_ccys(pos)
            out["fx"] = {"base": b, "quote": q, "units": pos["quantity"],
                         "leverage": pos.get("leverage") or 1,
                         "margin": pos["cost_basis"],
                         "notional_usd": exposure(pos),
                         "entry": pos["entry_price"], "last": pos["last_price"],
                         "carry_rate_long": self.carry_rate(b, q),
                         "pnl_in_quote": (pos.get("direction") or 1) * pos["quantity"] *
                         ((pos["last_price"] or pos["entry_price"]) - pos["entry_price"])}
        return out

    def income_to_date(self, key: str) -> float:
        qs = ",".join("?" for _ in INCOME_KINDS)
        with self._conn() as c:
            r = c.execute(f"SELECT COALESCE(SUM(amount),0) s FROM cash_events WHERE portfolio=? "
                          f"AND kind IN ({qs})", (key, *INCOME_KINDS)).fetchone()
        return float(r["s"])

    def nav_history(self, key: str) -> list[dict]:
        with self._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM nav_history WHERE portfolio=? ORDER BY nav_date", (key,))]

    def trades(self, key: str | None = None, limit: int = 100) -> list[dict]:
        q, args = "SELECT * FROM trades", []
        if key:
            q += " WHERE portfolio=?"
            args.append(key)
        with self._conn() as c:
            return [dict(r) for r in c.execute(q + " ORDER BY id DESC LIMIT ?", (*args, limit))]

    def last_trade_id(self) -> int:
        with self._conn() as c:
            r = c.execute("SELECT MAX(id) m FROM trades").fetchone()
        return int(r["m"] or 0)

    def pick_count(self) -> int:
        with self._conn() as c:
            return int(c.execute("SELECT COUNT(*) n FROM trades WHERE side IN ('buy','short')"
                                 ).fetchone()["n"])

    # ── Trading ──────────────────────────────────────────────────────────────
    def buy(self, key: str, *, symbol: str, name: str, asset_type: str, price: float,
            amount: float | None = None, quantity: float | None = None, sector: str = "",
            tag: str = "core", thesis: str = "", direction: int = 1,
            option: dict | None = None, fx: dict | None = None, bond: dict | None = None,
            borrow_rate: float | None = None, price_source: str = "market",
            leverage: float = 1.0, trade_date: date | None = None,
            enforce_rules: bool = True, dry_run: bool = False) -> TradeResult:
        """Open or add to a position (long buy, short sale, FX, bond, option).

        amount   — USD to commit (FX: the margin). quantity — shares / contracts / FX base
        units / bond face. Exactly one is required. leverage — FX only, 1–10. dry_run=True validates and sizes
        without writing (trade-ticket preview).
        fx   = {"base": "AUD", "quote": "JPY", "base_usd": 0.66, "quote_usd": 0.0064}
        bond = {"coupon": 0.085, "maturity": "2031-06-15"}
        """
        from iff import rules
        spec = config.PORTFOLIOS[key]
        self.portfolio(key)                     # raises for an unknown portfolio
        symbol = symbol.upper()
        direction = -1 if direction == -1 else 1
        if price is None or price <= 0:
            raise LedgerError(f"Invalid price for {symbol}: {price}")
        if direction == -1 and asset_type in ("option", "bond"):
            raise LedgerError("Short options and short bonds are not supported (unlimited or "
                              "hard-to-borrow risk). Buy puts instead.")
        mult = 100.0 if asset_type == "option" else 1.0
        if asset_type == "forex":
            if not fx or not fx.get("base_usd"):
                raise LedgerError(f"Missing USD conversion for {symbol}")
            base_usd = float(fx["base_usd"])
            leverage = float(leverage or 1)
            if not 1 <= leverage <= 50:
                raise LedgerError("Leverage must be between 1 and 50")
            units = quantity if quantity is not None else \
                _floor((amount or 0) * leverage / base_usd, 2)
            quantity = round(units, 2)
            cost = quantity * base_usd / leverage            # margin set aside
        elif asset_type == "commodity":
            leverage = float(leverage or 1)
            if not 1 <= leverage <= 50:
                raise LedgerError("Leverage must be between 1 and 50")
            if quantity is None:
                quantity = _floor((amount or 0) * leverage / price, 4)
            cost = quantity * price / leverage                # margin set aside
        elif asset_type == "bond":
            if quantity is None:
                quantity = _floor((amount or 0) / (price / 100.0), 2)
            cost = quantity * price / 100.0
        elif asset_type == "option":
            if quantity is None:
                quantity = float(int((amount or 0) // (price * mult)))
            cost = quantity * price * mult
        else:
            if quantity is None:
                q = (amount or 0) / price
                quantity = _floor(q, 6) if config.FRACTIONAL_SHARES else float(int(q))
            cost = quantity * price
        cost = round(cost, 2)
        if quantity <= 0 or cost <= 0:
            raise LedgerError(f"Position size rounds to zero for {symbol} at {price:,.4f}")
        is_short_equity = direction == -1 and asset_type in ("stock", "etf")
        cash_delta = cost if is_short_equity else -cost
        free = self.cash_breakdown(key)["free"]
        if cash_delta < 0 and cost > free + 0.01:
            raise LedgerError(f"Not enough free cash in {spec.name}: need ${cost:,.2f}, "
                              f"have ${free:,.2f} (short-sale collateral can't be spent)")
        if is_short_equity:
            margin = cost * config.SHORT_MARGIN_REQUIREMENT
            if margin > free + 0.01:
                raise LedgerError(f"Not enough free cash in {spec.name} to post short margin: "
                                  f"need ${margin:,.2f} "
                                  f"({config.SHORT_MARGIN_REQUIREMENT:.0%} of ${cost:,.2f}), "
                                  f"have ${free:,.2f}")
        existing = self.find_open(key, symbol)
        if asset_type not in ("forex", "commodity"):
            leverage = 1.0
        if existing and asset_type in ("forex", "commodity") and \
                abs((existing.get("leverage") or 1) - leverage) > 1e-9:
            raise LedgerError(f"Add-ons must use the position's leverage "
                              f"({existing.get('leverage') or 1:g}x)")
        if existing and (existing.get("direction") or 1) != direction:
            raise LedgerError(f"Opposite-direction trade on an open {symbol} position; "
                              "close it first")
        if enforce_rules:
            rules.check_trade(self, key, asset_type=asset_type, cost=cost, sector=sector,
                              tag=tag, existing=existing, option=option, direction=direction,
                              leverage=leverage)
        if dry_run:
            return TradeResult(-1, key, symbol, quantity, price, cost, bool(existing), cash_delta)
        td = _iso(trade_date or _today())
        now = datetime.now(UTC).isoformat()
        side = "short" if is_short_equity else "buy"
        with self._conn() as c:
            if existing:
                new_qty = existing["quantity"] + quantity
                new_cost = existing["cost_basis"] + cost
                if asset_type == "option":
                    entry = new_cost / (new_qty * mult)
                else:
                    entry = (existing["entry_price"] * existing["quantity"] +
                             price * quantity) / new_qty
                c.execute("UPDATE positions SET quantity=?, cost_basis=?, entry_price=?, "
                          "last_price=?, last_priced_at=? WHERE id=?",
                          (new_qty, new_cost, entry, price, now, existing["id"]))
                pid = existing["id"]
            else:
                o, f, b = option or {}, fx or {}, bond or {}
                br = (borrow_rate if borrow_rate is not None else config.DEFAULT_BORROW_RATE) \
                    if is_short_equity else None
                cur = c.execute(
                    "INSERT INTO positions(portfolio,symbol,name,asset_type,sector,tag,quantity,"
                    "cost_basis,entry_price,direction,multiplier,underlying,option_type,strike,"
                    "expiry,opened_at,last_price,last_priced_at,thesis,base_ccy,quote_ccy,"
                    "base_usd,quote_usd,borrow_rate,coupon,maturity,price_source,"
                    "last_accrual_date,realized_pl,leverage) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)",
                    (key, symbol, name, asset_type, sector, tag, quantity, cost, price,
                     direction, mult, o.get("underlying"), o.get("option_type"),
                     o.get("strike"), o.get("expiry"), td, price, now, thesis,
                     f.get("base"), f.get("quote"), f.get("base_usd"), f.get("quote_usd"),
                     br, b.get("coupon"), b.get("maturity"), price_source, td, leverage))
                pid = cur.lastrowid
            c.execute("UPDATE portfolios SET cash = cash + ? WHERE key=?", (cash_delta, key))
            c.execute("INSERT INTO trades(portfolio,position_id,trade_date,side,symbol,quantity,"
                      "price,amount,note,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (key, pid, td, side, symbol, quantity, price, cash_delta,
                       ("add-on" if existing else "open"), now))
        return TradeResult(pid, key, symbol, quantity, price, cost, bool(existing), cash_delta)

    def sell(self, key: str, symbol: str, price: float, quantity: float | None = None,
             trade_date: date | None = None, side: str | None = None, note: str = "",
             dry_run: bool = False) -> SellResult:
        """Reduce/close a position: sell a long, cover a short, expire, mature."""
        pos = self.find_open(key, symbol)
        if not pos:
            raise LedgerError(f"No open {symbol} position in {key}")
        qty = pos["quantity"] if quantity is None else min(float(quantity), pos["quantity"])
        if qty <= 0:
            raise LedgerError("Quantity must be positive")
        frac = qty / pos["quantity"]
        cost_part = pos["cost_basis"] * frac
        at, d = pos["asset_type"], pos.get("direction") or 1
        if at in ("stock", "etf") and d == -1:
            cash_delta = -qty * price                       # buy to cover
            realized = cost_part + cash_delta
            side = side or "cover"
        else:
            if at in ("forex", "commodity"):
                cash_delta = position_value(pos, price) * frac
            elif at == "option":
                cash_delta = qty * price * (pos["multiplier"] or 100)
            elif at == "bond":
                cash_delta = qty * price / 100.0
            else:
                cash_delta = qty * price
            realized = cash_delta - cost_part
            side = side or "sell"
        cash_delta, realized = round(cash_delta, 2), round(realized, 2)
        closed = frac >= 0.999999
        res = SellResult(pos["symbol"], qty, price, cash_delta, realized, side, closed)
        if dry_run:
            return res
        td = _iso(trade_date or _today())
        now = datetime.now(UTC).isoformat()
        with self._conn() as c:
            if closed:
                c.execute("UPDATE positions SET status='closed', closed_at=?, quantity=0, "
                          "cost_basis=0, last_price=?, last_priced_at=?, "
                          "realized_pl=COALESCE(realized_pl,0)+? WHERE id=?",
                          (td, price, now, realized, pos["id"]))
            else:
                c.execute("UPDATE positions SET quantity=?, cost_basis=?, "
                          "realized_pl=COALESCE(realized_pl,0)+? WHERE id=?",
                          (pos["quantity"] - qty, pos["cost_basis"] - cost_part, realized,
                           pos["id"]))
            c.execute("UPDATE portfolios SET cash = cash + ? WHERE key=?", (cash_delta, key))
            c.execute("INSERT INTO trades(portfolio,position_id,trade_date,side,symbol,quantity,"
                      "price,amount,note,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (key, pos["id"], td, side, pos["symbol"], qty, price, cash_delta, note,
                       now))
        return res

    def set_price(self, key: str, symbol: str, price: float, source: str = "manual") -> None:
        """Manual price (bonds, pre-listing IPOs). Bonds: % of par."""
        pos = self.find_open(key, symbol)
        if not pos:
            raise LedgerError(f"No open {symbol} position in {key}")
        if price <= 0:
            raise LedgerError("Price must be positive")
        with self._conn() as c:
            c.execute("UPDATE positions SET last_price=?, last_priced_at=?, price_source=? "
                      "WHERE id=?", (price, datetime.now(UTC).isoformat(), source,
                                     pos["id"]))

    # ── Auto-update ──────────────────────────────────────────────────────────
    def _cash_event(self, pos: dict, kind: str, day: str, amount: float, note: str) -> bool:
        amount = round(amount, 2)
        if amount == 0:
            return False
        with self._conn() as c:
            cur = c.execute("INSERT OR IGNORE INTO cash_events(portfolio,event_date,kind,symbol,"
                            "position_id,amount,note) VALUES (?,?,?,?,?,?,?)",
                            (pos["portfolio"], day, kind, pos["symbol"], pos["id"], amount, note))
            if cur.rowcount:
                c.execute("UPDATE portfolios SET cash = cash + ? WHERE key=?",
                          (amount, pos["portfolio"]))
                return True
        return False

    def mark(self, as_of: date | None = None) -> dict:
        """Daily auto-update. Safe to run multiple times per day."""
        as_of = as_of or _today()
        day = _iso(as_of)
        self.init_portfolios()
        report = {"date": day, "priced": 0, "missing_prices": [], "dividends": [],
                  "expired": [], "matured": [], "accruals": [], "interest": {},
                  "portfolios": {}}
        positions = self.open_positions()

        # 1a. Expire options whose expiry has passed
        expiring = [p for p in positions if p["asset_type"] == "option" and p["expiry"]
                    and date.fromisoformat(p["expiry"]) < as_of]
        if expiring:
            und_px = self.feed.last_prices(sorted({p["underlying"] for p in expiring}))
            for p in expiring:
                s = und_px.get(p["underlying"])
                if s is None:
                    report["missing_prices"].append(p["underlying"])
                    continue
                intrinsic = option_intrinsic(p["option_type"], p["strike"], s)
                self.sell(p["portfolio"], p["symbol"], intrinsic, trade_date=as_of,
                          side="expire", note=f"Expired; underlying {p['underlying']} ${s:,.2f}")
                report["expired"].append({"symbol": p["symbol"], "intrinsic": intrinsic,
                                          "portfolio": p["portfolio"]})
        # 1b. Redeem matured bonds at par (accrue coupon up to maturity first)
        for p in positions:
            if p["asset_type"] == "bond" and p.get("maturity") and \
                    date.fromisoformat(p["maturity"]) <= as_of:
                self._accrue(p, date.fromisoformat(p["maturity"]), report)
                self.sell(p["portfolio"], p["symbol"], 100.0, trade_date=as_of, side="mature",
                          note="Redeemed at par")
                report["matured"].append({"symbol": p["symbol"], "portfolio": p["portfolio"]})
        positions = self.open_positions()

        # 2. Prices (+ USD conversion legs for FX crosses)
        want = set()
        for p in positions:
            if p["asset_type"] == "bond" and (p.get("price_source") or "market") != "market":
                continue
            want.add(p["symbol"])
            if p["asset_type"] == "forex":
                b, q = fx_ccys(p)
                if b != "USD" and q != "USD":
                    want.add(f"{b}USD=X")
        prices = self.feed.last_prices(sorted(want)) if want else {}
        now = datetime.now(UTC).isoformat()
        with self._conn() as c:
            for p in positions:
                px = prices.get(p["symbol"])
                manual = (p.get("price_source") or "market") == "manual"
                if px is None or px <= 0:
                    if not manual:
                        report["missing_prices"].append(p["symbol"])
                    continue
                upd = {"last_price": px, "last_priced_at": now}
                if manual:                 # e.g. an IPO that has started trading
                    upd["price_source"] = "market"
                if p["asset_type"] == "forex":
                    b, q = fx_ccys(p)
                    if q == "USD":
                        upd.update(base_usd=px, quote_usd=1.0)
                    elif b == "USD":
                        upd.update(base_usd=1.0, quote_usd=1.0 / px)
                    elif prices.get(f"{b}USD=X"):
                        bu = prices[f"{b}USD=X"]
                        upd.update(base_usd=bu, quote_usd=bu / px)
                sets = ", ".join(f"{k}=?" for k in upd)
                c.execute(f"UPDATE positions SET {sets} WHERE id=?", (*upd.values(), p["id"]))
                report["priced"] += 1
        positions = self.open_positions()

        # 2b. Margin stop-out (forex & commodities)
        for p in positions:
            if p["asset_type"] not in ("forex", "commodity") or not p.get("last_price"):
                continue
            lim = config.PORTFOLIOS[p["portfolio"]].risk_limits
            so = lim.get("forex_stop_out", 0.5)
            loss = p["cost_basis"] - position_value(p, None)
            if p["cost_basis"] > 0 and loss >= so * p["cost_basis"]:
                r = self.sell(p["portfolio"], p["symbol"], p["last_price"], trade_date=as_of,
                              side="stop_out", note=f"Margin stop-out: lost {loss / p['cost_basis']:.0%} "
                                                    f"of margin at {p.get('leverage') or 1:g}x")
                report.setdefault("stop_outs", []).append(
                    {"symbol": p["symbol"], "portfolio": p["portfolio"], "realized": r.realized})
        positions = self.open_positions()

        # 3. Dividends: credit longs, charge shorts
        for p in positions:
            if p["asset_type"] not in ("stock", "etf"):
                continue
            try:
                divs = self.feed.dividends(p["symbol"])
            except Exception as e:  # noqa: BLE001
                log.warning("dividends unavailable for %s: %s", p["symbol"], e)
                continue
            short = (p.get("direction") or 1) == -1
            for ex, per in sorted(divs.items()):
                if not (p["opened_at"] < ex <= day):
                    continue
                amt = per * p["quantity"] * (-1 if short else 1)
                kind = "short_dividend" if short else "dividend"
                if self._cash_event(p, kind, ex, amt, f"${per:.4f}/sh × {p['quantity']:.4f}"):
                    report["dividends"].append({"portfolio": p["portfolio"],
                                                "symbol": p["symbol"], "ex_date": ex,
                                                "amount": round(amt, 2)})

        # 4. Per-position accruals: FX carry, borrow fees, bond coupons
        for p in positions:
            self._accrue(p, as_of, report)

        # 5. Cash interest (simple daily accrual at the T-bill yield)
        try:
            cy = self.feed.cash_yield()
        except Exception:  # noqa: BLE001
            cy = 0.0
        for key in config.PORTFOLIOS:
            p = self.portfolio(key)
            last = date.fromisoformat(p["last_interest_date"] or p["inception"])
            days = (as_of - last).days
            cb = self.cash_breakdown(key)
            free = max(cb["free"], 0.0)
            rebate = config.SHORT_PROCEEDS_REBATE
            amt = round((free * cy + cb["short_proceeds_held"] * rebate) * days / 365, 2) \
                if days > 0 else 0.0
            if amt > 0:
                note = f"{days}d @ {cy:.2%} on ${free:,.0f} free cash"
                if cb["short_proceeds_held"]:
                    note += (f"; short collateral ${cb['collateral_total']:,.0f} "
                             f"earns {rebate:.2%}")
                with self._conn() as c:
                    c.execute("INSERT OR IGNORE INTO cash_events(portfolio,event_date,kind,amount,"
                              "note) VALUES (?,?,?,?,?)", (key, day, "interest", amt, note))
                    c.execute("UPDATE portfolios SET cash = cash + ? WHERE key=?", (amt, key))
                report["interest"][key] = amt
            if days > 0:
                with self._conn() as c:
                    c.execute("UPDATE portfolios SET last_interest_date=? WHERE key=?",
                              (day, key))

        # 6. Benchmarks (total return from the last close before inception)
        base_day = config.INCEPTION_DATE - timedelta(days=1)
        rel: dict[str, float | None] = {}
        for sym in config.BENCHMARKS:
            try:
                rel[sym] = self.feed.total_return_ratio(sym, base_day, as_of)
            except Exception as e:  # noqa: BLE001
                log.warning("benchmark %s unavailable: %s", sym, e)
                rel[sym] = None

        # 7. NAV rows
        for key, spec in config.PORTFOLIOS.items():
            p = self.portfolio(key)
            open_pos = self.open_positions(key)
            invested = sum(position_value(x, None) for x in open_pos)
            nav = p["cash"] + invested
            cap = p["starting_capital"]
            spy_nav = cap * rel["SPY"] if rel.get("SPY") else None
            agg_nav = cap * rel["AGG"] if rel.get("AGG") else None
            bench_nav = None
            if all(rel.get(s) for s, w in spec.benchmark.items() if w > 0):
                bench_nav = cap * sum(w * (rel[s] or 0) for s, w in spec.benchmark.items())
            with self._conn() as c:
                c.execute("INSERT OR REPLACE INTO nav_history VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (key, day, p["cash"], invested, nav, self.income_to_date(key),
                           len(open_pos), bench_nav, spy_nav, agg_nav))
            report["portfolios"][key] = {"nav": nav, "cash": p["cash"], "invested": invested,
                                         "positions": len(open_pos), "benchmark_nav": bench_nav}
        return report

    def _accrue(self, p: dict, upto: date, report: dict) -> None:
        last = date.fromisoformat(p.get("last_accrual_date") or p["opened_at"])
        days = (upto - last).days
        if days <= 0:
            return
        day = _iso(upto)
        d = p.get("direction") or 1
        px = p.get("last_price") or p["entry_price"]
        if p["asset_type"] == "forex":                 # carry on the FULL notional
            b, q = fx_ccys(p)
            cr = self.carry_rate(b, q)
            base_usd = p.get("base_usd") or (px if q == "USD" else 1.0 if b == "USD" else None)
            if cr is not None and base_usd:
                amt = d * p["quantity"] * cr * days / 365 * base_usd
                note = (f"{days}d × {p['quantity']:,.0f} {b} × ({b} − {q} rate "
                        f"{cr:+.2%}) {'long' if d == 1 else 'short'}")
                if self._cash_event(p, "fx_carry", day, amt, note):
                    report["accruals"].append({"symbol": p["symbol"], "kind": "fx_carry",
                                               "amount": round(amt, 2)})
        elif p["asset_type"] in ("stock", "etf") and d == -1:
            br = p.get("borrow_rate") if p.get("borrow_rate") is not None else \
                config.DEFAULT_BORROW_RATE
            amt = -p["quantity"] * px * br * days / 365
            if self._cash_event(p, "borrow_fee", day, amt, f"{days}d @ {br:.2%} on short value"):
                report["accruals"].append({"symbol": p["symbol"], "kind": "borrow_fee",
                                           "amount": round(amt, 2)})
        elif p["asset_type"] == "bond" and p.get("coupon"):
            amt = p["quantity"] * p["coupon"] * days / 365
            if self._cash_event(p, "coupon", day, amt, f"{days}d @ {p['coupon']:.3%} coupon"):
                report["accruals"].append({"symbol": p["symbol"], "kind": "coupon",
                                           "amount": round(amt, 2)})
        with self._conn() as c:
            c.execute("UPDATE positions SET last_accrual_date=? WHERE id=?", (day, p["id"]))

    # ── Reporting ────────────────────────────────────────────────────────────
    def performance(self, key: str) -> dict:
        p = self.portfolio(key)
        spec = config.PORTFOLIOS[key]
        hist = self.nav_history(key)
        cap = p["starting_capital"]
        nav = self.nav(key)
        last = hist[-1] if hist else {}
        bench = last.get("benchmark_nav")
        days = max((_today() - date.fromisoformat(p["inception"])).days, 0)
        ret = nav / cap - 1
        open_pos = self.open_positions(key)
        cb = self.cash_breakdown(key)
        return {
            "key": key, "name": spec.name, "short": spec.short, "color": spec.color,
            "target": spec.target_return, "nav": nav,
            # "cash" / "cash_pct" = free cash: excludes short-sale collateral
            "cash": cb["free"], "cash_pct": cb["free_pct"],
            "cash_total": cb["total"], "cash_detail": cb, "return": ret,
            "benchmark_return": (bench / cap - 1) if bench else None,
            "spy_return": (last["spy_nav"] / cap - 1) if last.get("spy_nav") else None,
            "agg_return": (last["agg_nav"] / cap - 1) if last.get("agg_nav") else None,
            "income": self.income_to_date(key), "positions": len(open_pos),
            "gross_long": sum(exposure(x) for x in open_pos if not (
                x["asset_type"] in ("stock", "etf") and (x.get("direction") or 1) == -1)),
            "gross_short": sum(exposure(x) for x in open_pos if
                               x["asset_type"] in ("stock", "etf") and
                               (x.get("direction") or 1) == -1),
            "min_positions": spec.min_positions, "max_positions": spec.max_positions,
            "days": days, "as_of": last.get("nav_date"),
            "benchmark_label": " / ".join(f"{int(w * 100)}% {s}" for s, w in
                                          spec.benchmark.items() if w > 0),
        }

    def analytics(self, key: str, as_of: date | None = None) -> dict:
        """Per-portfolio analytics: monthly income, cost basis, gains/losses, returns."""
        as_of = as_of or _today()
        p = self.portfolio(key)
        cap = p["starting_capital"]
        nav_now = self.nav(key)
        hist = self.nav_history(key)
        inception = date.fromisoformat(p["inception"])

        # Monthly income by kind
        qs = ",".join("?" for _ in INCOME_KINDS)
        with self._conn() as c:
            rows = c.execute(
                f"SELECT substr(event_date,1,7) m, kind, SUM(amount) s FROM cash_events "
                f"WHERE portfolio=? AND kind IN ({qs}) GROUP BY m, kind ORDER BY m",
                (key, *INCOME_KINDS)).fetchall()
            closed = [dict(r) for r in c.execute(
                "SELECT symbol, realized_pl FROM positions WHERE portfolio=? AND "
                "COALESCE(realized_pl,0) != 0", (key,))]
        monthly: dict[str, dict] = {}
        for r in rows:
            m = monthly.setdefault(r["m"], {"month": r["m"], "total": 0.0})
            m[r["kind"]] = round(float(r["s"]), 2)
            m["total"] = round(m["total"] + float(r["s"]), 2)
        monthly_list = list(monthly.values())

        # Cost basis and gains/losses
        open_pos = self.open_positions(key)
        long_cost = sum(x["cost_basis"] for x in open_pos if not (
            x["asset_type"] in ("stock", "etf") and (x.get("direction") or 1) == -1))
        short_proceeds = sum(x["cost_basis"] for x in open_pos
                             if x["asset_type"] in ("stock", "etf") and
                             (x.get("direction") or 1) == -1)
        unreal = [unrealized_pl(x) for x in open_pos]
        realized = [r["realized_pl"] for r in closed]

        # Trailing & cumulative returns from the daily NAV history
        def nav_on_or_before(d: date):
            row = None
            for h in hist:
                if h["nav_date"] <= d.isoformat():
                    row = h
                else:
                    break
            return row

        last = hist[-1] if hist else None
        last_date = date.fromisoformat(last["nav_date"]) if last else as_of
        end_nav = last["nav"] if last else nav_now
        end_bench = last["benchmark_nav"] if last else None

        def period(days: int | None, start: date | None = None) -> dict:
            start = start or (last_date - timedelta(days=days))
            if start < inception:
                return {"portfolio": None, "benchmark": None,
                        "note": f"needs {days or (last_date - start).days} days of history"}
            if start == inception or start == inception - timedelta(days=1):
                base_nav, base_bench = cap, cap
            else:
                row = nav_on_or_before(start)
                if not row:
                    return {"portfolio": None, "benchmark": None, "note": "no history yet"}
                base_nav, base_bench = row["nav"], row["benchmark_nav"]
            return {"portfolio": end_nav / base_nav - 1 if base_nav else None,
                    "benchmark": (end_bench / base_bench - 1) if end_bench and base_bench
                    else None}

        ytd_start = max(date(last_date.year, 1, 1) - timedelta(days=1), inception)
        returns = {
            "1M": period(30), "3M": period(91), "6M": period(182), "1Y": period(365),
            "YTD": period(None, ytd_start),
            "Since inception": {"portfolio": end_nav / cap - 1,
                                "benchmark": (end_bench / cap - 1) if end_bench else None},
        }
        age = (last_date - inception).days
        if age >= 365:
            yrs = age / 365.25
            returns["Annualized"] = {
                "portfolio": (end_nav / cap) ** (1 / yrs) - 1,
                "benchmark": ((end_bench / cap) ** (1 / yrs) - 1) if end_bench else None}
        income_total = self.income_to_date(key)
        months_live = max(1, (last_date.year - inception.year) * 12 +
                          last_date.month - inception.month + 1)
        return {
            "key": key, "as_of": last["nav_date"] if last else None, "nav": nav_now,
            "starting_capital": cap, "cash": p["cash"],
            "cost_basis": round(long_cost, 2), "short_proceeds": round(short_proceeds, 2),
            "unrealized_gains": round(sum(u for u in unreal if u > 0), 2),
            "unrealized_losses": round(sum(u for u in unreal if u < 0), 2),
            "realized_gains": round(sum(r for r in realized if r > 0), 2),
            "realized_losses": round(sum(r for r in realized if r < 0), 2),
            "income_total": round(income_total, 2),
            "income_avg_month": round(income_total / months_live, 2),
            "income_yield_on_capital": income_total / cap * (12 / months_live),
            "monthly_income": monthly_list, "returns": returns,
            "total_gain": round(nav_now - cap, 2),
        }

    def scoreboard(self) -> list[dict]:
        self.init_portfolios()
        return [self.performance(k) for k in config.PORTFOLIOS]

    def export(self, out_dir: Path | None = None) -> Path:
        """Write a timestamped JSON snapshot of the whole ledger (backup / site feed)."""
        out_dir = Path(out_dir or config.DATA_DIR / "exports")
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / config.stamped("ledger_snapshot", "json")
        data = {
            "_generated": datetime.now(UTC).isoformat(),
            "scoreboard": self.scoreboard(),
            "holdings": {k: self.holdings(k) for k in config.PORTFOLIOS},
            "trades": self.trades(limit=10_000),
            "fx_rates": self.fx_rates(),
        }
        path.write_text(json.dumps(data, indent=2, default=str))
        return path


def iter_keys(keys: Iterable[str] | None = None) -> list[str]:
    return list(keys) if keys else list(config.PORTFOLIOS)
