# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/ledger.py
# Created:  2026-12-01 04:25 UTC
# Updated:  2026-12-01 04:25 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  SQLite portfolio ledger: positions, trades, dividends, cash
#           interest, option expiry, daily auto mark-to-market, benchmarks.
# ──────────────────────────────────────────────────────────────────────────────
"""Portfolio ledger with automatic daily updates.

`mark()` is the auto-updater. Run it once a day (cron / scheduler) and it:
  1. prices every open position (stocks, ETFs, options, forex),
  2. settles any expired options at intrinsic value,
  3. credits dividends paid since each position was opened,
  4. accrues T-bill interest on uninvested cash,
  5. values each portfolio's blended S&P 500 / bond benchmark,
  6. writes one NAV row per portfolio per day (idempotent).
"""
from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional, Protocol

from iff import config

log = logging.getLogger("iff.ledger")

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
    asset_type TEXT NOT NULL,          -- stock | etf | option | forex
    sector TEXT,
    tag TEXT DEFAULT 'core',           -- core | special_situation
    quantity REAL NOT NULL,            -- shares | contracts | USD notional (forex)
    cost_basis REAL NOT NULL,          -- total $ paid (incl. add-ons)
    entry_price REAL NOT NULL,         -- average entry
    direction INTEGER DEFAULT 1,       -- forex: +1 long base, -1 short base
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
    side TEXT NOT NULL,                -- buy | sell | expire
    symbol TEXT NOT NULL, quantity REAL NOT NULL, price REAL NOT NULL,
    amount REAL NOT NULL, note TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cash_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    portfolio TEXT NOT NULL, event_date TEXT NOT NULL,
    kind TEXT NOT NULL,                -- dividend | interest | deposit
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
"""


# ── Market feed (injectable for tests) ────────────────────────────────────────
class MarketFeed(Protocol):
    def last_prices(self, symbols: list[str]) -> dict[str, float]: ...
    def dividends(self, symbol: str) -> dict[str, float]: ...      # {YYYY-MM-DD: $/share}
    def total_return_ratio(self, symbol: str, base_day: date, day: date) -> Optional[float]: ...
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
def position_value(pos: dict, price: Optional[float]) -> float:
    """Market value in USD."""
    if price is None:
        price = pos.get("last_price") or pos["entry_price"]
    at = pos["asset_type"]
    if at == "option":
        return pos["quantity"] * price * (pos.get("multiplier") or 100)
    if at == "forex":
        notional, entry, d = pos["quantity"], pos["entry_price"], pos.get("direction") or 1
        if pos["symbol"].startswith("USD"):          # USD/XXX: P&L lands in XXX
            return notional * (1 + d * (1 - entry / price))
        return notional * (1 + d * (price / entry - 1))  # XXX/USD
    return pos["quantity"] * price


def option_intrinsic(option_type: str, strike: float, underlying_price: float) -> float:
    if option_type == "call":
        return max(0.0, underlying_price - strike)
    return max(0.0, strike - underlying_price)


def _today() -> date:
    return datetime.now(timezone.utc).date()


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
    amount: float
    added_to_existing: bool


class Ledger:
    def __init__(self, db_path: Path | str | None = None, feed: MarketFeed | None = None):
        self.db_path = Path(db_path or config.DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.feed: MarketFeed = feed or YahooFeed()
        with self._conn() as c:
            c.executescript(SCHEMA)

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
        """Create any missing portfolios and record benchmark base prices."""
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
        self._ensure_benchmark_base(inception)
        return created

    def _ensure_benchmark_base(self, inception: date) -> None:
        """Record the benchmark base date (last close before inception)."""
        base_day = inception - timedelta(days=1)
        with self._conn() as c:
            for sym in config.BENCHMARKS:
                c.execute("INSERT OR IGNORE INTO benchmark_base VALUES (?,?,?)",
                          (sym, _iso(base_day), 0.0))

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

    def find_open(self, key: str, symbol: str) -> Optional[dict]:
        with self._conn() as c:
            r = c.execute("SELECT * FROM positions WHERE portfolio=? AND symbol=? AND "
                          "status='open'", (key, symbol.upper())).fetchone()
        return dict(r) if r else None

    def nav(self, key: str) -> float:
        p = self.portfolio(key)
        return p["cash"] + sum(position_value(x, None) for x in self.open_positions(key))

    def holdings(self, key: str) -> list[dict]:
        nav = self.nav(key)
        out = []
        for pos in self.open_positions(key):
            mv = position_value(pos, None)
            out.append({**pos, "market_value": mv, "weight": mv / nav if nav else 0,
                        "unrealized": mv - pos["cost_basis"],
                        "unrealized_pct": (mv / pos["cost_basis"] - 1) if pos["cost_basis"] else 0})
        return out

    def income_to_date(self, key: str) -> float:
        with self._conn() as c:
            r = c.execute("SELECT COALESCE(SUM(amount),0) s FROM cash_events WHERE portfolio=? "
                          "AND kind IN ('dividend','interest')", (key,)).fetchone()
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

    def pick_count(self) -> int:
        with self._conn() as c:
            return int(c.execute("SELECT COUNT(*) n FROM trades WHERE side='buy'").fetchone()["n"])

    # ── Trading ──────────────────────────────────────────────────────────────
    def buy(self, key: str, *, symbol: str, name: str, asset_type: str, price: float,
            amount: float | None = None, quantity: float | None = None, sector: str = "",
            tag: str = "core", thesis: str = "", direction: int = 1,
            option: dict | None = None, trade_date: date | None = None,
            enforce_rules: bool = True) -> TradeResult:
        """Open (or add to) a position. Exactly one of amount/quantity."""
        from iff import rules
        spec = config.PORTFOLIOS[key]
        p = self.portfolio(key)
        symbol = symbol.upper()
        if price is None or price <= 0:
            raise LedgerError(f"Invalid price for {symbol}: {price}")
        mult = 100.0 if asset_type == "option" else 1.0
        if quantity is None:
            if amount is None:
                raise LedgerError("Provide amount or quantity")
            if asset_type == "forex":
                quantity = round(amount, 2)
            elif asset_type == "option":
                quantity = float(int(amount // (price * mult)))
            else:
                quantity = amount / price if config.FRACTIONAL_SHARES else float(int(amount // price))
                quantity = round(quantity, 6)
        cost = quantity if asset_type == "forex" else quantity * price * mult
        cost = round(cost, 2)
        if quantity <= 0 or cost <= 0:
            raise LedgerError(f"Position size rounds to zero for {symbol} at ${price:,.2f}")
        if cost > p["cash"] + 0.01:
            raise LedgerError(f"Not enough cash in {spec.name}: need ${cost:,.2f}, "
                              f"have ${p['cash']:,.2f}")
        existing = self.find_open(key, symbol)
        if enforce_rules:
            rules.check_trade(self, key, asset_type=asset_type, cost=cost, sector=sector,
                              tag=tag, existing=existing, option=option, direction=direction)
        td = _iso(trade_date or _today())
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as c:
            if existing:
                if asset_type == "forex" and (existing["direction"] or 1) != direction:
                    raise LedgerError("Opposite-direction forex add-on; close the position first")
                new_qty = existing["quantity"] + quantity
                new_cost = existing["cost_basis"] + cost
                entry = (new_cost / new_qty) if asset_type != "forex" else (
                    (existing["entry_price"] * existing["quantity"] + price * quantity) / new_qty)
                if asset_type == "option":
                    entry = new_cost / (new_qty * mult)
                c.execute("UPDATE positions SET quantity=?, cost_basis=?, entry_price=?, "
                          "last_price=?, last_priced_at=? WHERE id=?",
                          (new_qty, new_cost, entry, price, now, existing["id"]))
                pid = existing["id"]
            else:
                o = option or {}
                cur = c.execute(
                    "INSERT INTO positions(portfolio,symbol,name,asset_type,sector,tag,quantity,"
                    "cost_basis,entry_price,direction,multiplier,underlying,option_type,strike,"
                    "expiry,opened_at,last_price,last_priced_at,thesis) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (key, symbol, name, asset_type, sector, tag, quantity, cost, price,
                     direction, mult, o.get("underlying"), o.get("option_type"),
                     o.get("strike"), o.get("expiry"), td, price, now, thesis))
                pid = cur.lastrowid
            c.execute("UPDATE portfolios SET cash = cash - ? WHERE key=?", (cost, key))
            c.execute("INSERT INTO trades(portfolio,position_id,trade_date,side,symbol,quantity,"
                      "price,amount,note,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (key, pid, td, "buy", symbol, quantity, price, -cost,
                       ("add-on" if existing else "open"), now))
        return TradeResult(pid, key, symbol, quantity, price, cost, bool(existing))

    def sell(self, key: str, symbol: str, price: float, quantity: float | None = None,
             trade_date: date | None = None, side: str = "sell", note: str = "") -> float:
        pos = self.find_open(key, symbol)
        if not pos:
            raise LedgerError(f"No open {symbol} position in {key}")
        qty = pos["quantity"] if quantity is None else min(quantity, pos["quantity"])
        frac = qty / pos["quantity"]
        if pos["asset_type"] == "forex":
            proceeds = position_value(pos, price) * frac
        else:
            proceeds = qty * price * (pos["multiplier"] or 1)
        proceeds = round(proceeds, 2)
        td = _iso(trade_date or _today())
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as c:
            if frac >= 0.999999:
                c.execute("UPDATE positions SET status='closed', closed_at=?, quantity=0, "
                          "last_price=?, last_priced_at=? WHERE id=?", (td, price, now, pos["id"]))
            else:
                c.execute("UPDATE positions SET quantity=?, cost_basis=? WHERE id=?",
                          (pos["quantity"] - qty, pos["cost_basis"] * (1 - frac), pos["id"]))
            c.execute("UPDATE portfolios SET cash = cash + ? WHERE key=?", (proceeds, key))
            c.execute("INSERT INTO trades(portfolio,position_id,trade_date,side,symbol,quantity,"
                      "price,amount,note,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (key, pos["id"], td, side, pos["symbol"], qty, price, proceeds, note, now))
        return proceeds

    # ── Auto-update ──────────────────────────────────────────────────────────
    def mark(self, as_of: date | None = None) -> dict:
        """Daily auto-update. Safe to run multiple times per day."""
        as_of = as_of or _today()
        self.init_portfolios()
        report = {"date": _iso(as_of), "priced": 0, "missing_prices": [], "dividends": [],
                  "expired": [], "interest": {}, "portfolios": {}}
        positions = self.open_positions()

        # 1. Expire options whose expiry has passed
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
            positions = self.open_positions()

        # 2. Price everything
        prices = self.feed.last_prices(sorted({p["symbol"] for p in positions})) if positions else {}
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as c:
            for p in positions:
                px = prices.get(p["symbol"])
                if px is None or px <= 0:
                    report["missing_prices"].append(p["symbol"])
                    continue
                c.execute("UPDATE positions SET last_price=?, last_priced_at=? WHERE id=?",
                          (px, now, p["id"]))
                report["priced"] += 1

        # 3. Dividends (ex-date after the position was opened, on or before as_of)
        for p in positions:
            if p["asset_type"] not in ("stock", "etf"):
                continue
            try:
                divs = self.feed.dividends(p["symbol"])
            except Exception as e:  # noqa: BLE001
                log.warning("dividends unavailable for %s: %s", p["symbol"], e)
                continue
            for ex, per in sorted(divs.items()):
                if not (p["opened_at"] < ex <= _iso(as_of)):
                    continue
                amt = round(per * p["quantity"], 2)
                if amt <= 0:
                    continue
                with self._conn() as c:
                    cur = c.execute(
                        "INSERT OR IGNORE INTO cash_events(portfolio,event_date,kind,symbol,"
                        "position_id,amount,note) VALUES (?,?,?,?,?,?,?)",
                        (p["portfolio"], ex, "dividend", p["symbol"], p["id"], amt,
                         f"${per:.4f}/sh × {p['quantity']:.4f}"))
                    if cur.rowcount:
                        c.execute("UPDATE portfolios SET cash = cash + ? WHERE key=?",
                                  (amt, p["portfolio"]))
                        report["dividends"].append({"portfolio": p["portfolio"],
                                                    "symbol": p["symbol"], "ex_date": ex,
                                                    "amount": amt})

        # 4. Cash interest (simple daily accrual at the T-bill yield)
        try:
            cy = self.feed.cash_yield()
        except Exception:  # noqa: BLE001
            cy = 0.0
        for key in config.PORTFOLIOS:
            p = self.portfolio(key)
            last = date.fromisoformat(p["last_interest_date"] or p["inception"])
            days = (as_of - last).days
            if days > 0 and cy > 0 and p["cash"] > 0:
                amt = round(p["cash"] * cy * days / 365, 2)
                with self._conn() as c:
                    c.execute("INSERT OR IGNORE INTO cash_events(portfolio,event_date,kind,amount,"
                              "note) VALUES (?,?,?,?,?)", (key, _iso(as_of), "interest", amt,
                                                          f"{days}d @ {cy:.2%}"))
                    c.execute("UPDATE portfolios SET cash = cash + ? WHERE key=?", (amt, key))
                report["interest"][key] = amt
            if days > 0:
                with self._conn() as c:
                    c.execute("UPDATE portfolios SET last_interest_date=? WHERE key=?",
                              (_iso(as_of), key))

        # 5. Benchmarks
        base_day = config.INCEPTION_DATE - timedelta(days=1)
        rel: dict[str, Optional[float]] = {}
        for sym in config.BENCHMARKS:
            try:
                rel[sym] = self.feed.total_return_ratio(sym, base_day, as_of)
            except Exception as e:  # noqa: BLE001
                log.warning("benchmark %s unavailable: %s", sym, e)
                rel[sym] = None

        # 6. NAV rows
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
                          (key, _iso(as_of), p["cash"], invested, nav, self.income_to_date(key),
                           len(open_pos), bench_nav, spy_nav, agg_nav))
            report["portfolios"][key] = {"nav": nav, "cash": p["cash"], "invested": invested,
                                         "positions": len(open_pos), "benchmark_nav": bench_nav}
        return report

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
        return {
            "key": key, "name": spec.name, "short": spec.short, "color": spec.color,
            "target": spec.target_return, "nav": nav, "cash": p["cash"],
            "cash_pct": p["cash"] / nav if nav else 0, "return": ret,
            "benchmark_return": (bench / cap - 1) if bench else None,
            "spy_return": (last["spy_nav"] / cap - 1) if last.get("spy_nav") else None,
            "agg_return": (last["agg_nav"] / cap - 1) if last.get("agg_nav") else None,
            "income": self.income_to_date(key), "positions": len(self.open_positions(key)),
            "min_positions": spec.min_positions, "max_positions": spec.max_positions,
            "days": days, "as_of": last.get("nav_date"),
            "benchmark_label": " / ".join(f"{int(w * 100)}% {s}" for s, w in
                                          spec.benchmark.items() if w > 0),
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
            "_generated": datetime.now(timezone.utc).isoformat(),
            "scoreboard": self.scoreboard(),
            "holdings": {k: self.holdings(k) for k in config.PORTFOLIOS},
            "trades": self.trades(limit=10_000),
        }
        path.write_text(json.dumps(data, indent=2, default=str))
        return path


def iter_keys(keys: Iterable[str] | None = None) -> list[str]:
    return list(keys) if keys else list(config.PORTFOLIOS)
