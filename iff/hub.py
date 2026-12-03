# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/hub.py
# Created:  2026-12-01 06:45 UTC
# Updated:  2026-12-01 12:05 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Investment Hub core: portfolio managers, permissions, decision log
#           (every buy/sell carries a thesis), watchlists, trade execution.
# ──────────────────────────────────────────────────────────────────────────────
"""Investment Hub.

Four portfolio managers (PMs), one per portfolio. A PM can research anything,
but can only trade and log decisions for the portfolio(s) assigned to them.
Admins can do everything. Every buy and sell is written to the decision log
with the PM's thesis, conviction, price target, stop and time horizon, so the
channel has a permanent, auditable record of *why* each move was made.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from iff import config, rules
from iff import market_data as md
from iff.ledger import Ledger, LedgerError

HUB_SCHEMA = """
CREATE TABLE IF NOT EXISTS managers (
    portfolio TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT,
    title TEXT,
    bio TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    portfolio TEXT NOT NULL,
    symbol TEXT NOT NULL,
    name TEXT,
    action TEXT NOT NULL,          -- buy | add | short | trim | sell | hold | watch | avoid
    status TEXT NOT NULL,          -- executed | noted
    thesis TEXT NOT NULL,
    conviction INTEGER,            -- 1-5
    target_price REAL,
    stop_price REAL,
    horizon TEXT,
    quantity REAL, price REAL, amount REAL,
    trade_id INTEGER,
    author_name TEXT, author_email TEXT,
    created_at TEXT NOT NULL,
    episode_dir TEXT
);
CREATE TABLE IF NOT EXISTS watchlist (
    portfolio TEXT NOT NULL,
    symbol TEXT NOT NULL,
    name TEXT,
    note TEXT,
    target_entry REAL,
    added_by TEXT,
    added_at TEXT NOT NULL,
    PRIMARY KEY (portfolio, symbol)
);
"""

TRADE_ACTIONS = ("buy", "add", "short", "trim", "sell")
REASONS_REQUIRED = 3            # every trade carries exactly three short reasons
MAX_REASON_CHARS = 120
NOTE_ACTIONS = ("hold", "watch", "avoid")
MIN_THESIS_CHARS = 20


class HubError(ValueError):
    pass


class PermissionDenied(HubError):
    pass


@dataclass
class Actor:
    """Who is acting. Built from the logged-in user (or the CLI)."""
    name: str
    email: str = ""
    is_admin: bool = False


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _opt_float(v) -> float | None:
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError) as e:
        raise HubError(f"Not a number: {v!r}") from e


class Hub:
    def __init__(self, ledger: Ledger | None = None):
        self.ledger = ledger or Ledger()
        with self.ledger._conn() as c:
            c.executescript(HUB_SCHEMA)
            have = {r["name"] for r in c.execute("PRAGMA table_info(decisions)")}
            if "reasons" not in have:
                c.execute("ALTER TABLE decisions ADD COLUMN reasons TEXT")
        self.ledger.init_portfolios()

    # ── Managers & permissions ───────────────────────────────────────────────
    def managers(self) -> dict[str, dict]:
        with self.ledger._conn() as c:
            rows = {r["portfolio"]: dict(r) for r in c.execute("SELECT * FROM managers")}
        return {k: rows.get(k, {"portfolio": k, "name": "Unassigned", "email": "",
                                "title": "Portfolio Manager", "bio": ""})
                for k in config.PORTFOLIOS}

    def set_manager(self, portfolio: str, name: str, email: str = "", title: str = "",
                    bio: str = "") -> dict:
        if portfolio not in config.PORTFOLIOS:
            raise HubError(f"Unknown portfolio {portfolio!r}")
        if not name.strip():
            raise HubError("Manager name is required")
        with self.ledger._conn() as c:
            c.execute("INSERT OR REPLACE INTO managers VALUES (?,?,?,?,?,?)",
                      (portfolio, name.strip(), email.strip().lower(),
                       title.strip() or f"{config.PORTFOLIOS[portfolio].name} Manager",
                       bio.strip(), _now()))
        return self.managers()[portfolio]

    def portfolios_for(self, actor: Actor) -> list[str]:
        """Portfolios this person may trade."""
        if actor.is_admin:
            return list(config.PORTFOLIOS)
        email = (actor.email or "").lower()
        return [k for k, m in self.managers().items() if email and m.get("email") == email]

    def can_access(self, actor: Actor) -> bool:
        return actor.is_admin or bool(self.portfolios_for(actor))

    def require(self, actor: Actor, portfolio: str) -> None:
        if portfolio not in config.PORTFOLIOS:
            raise HubError(f"Unknown portfolio {portfolio!r}")
        if portfolio not in self.portfolios_for(actor):
            raise PermissionDenied(f"{actor.name} does not manage the "
                                   f"{config.PORTFOLIOS[portfolio].name}")

    # ── Decisions ────────────────────────────────────────────────────────────
    @staticmethod
    def clean_reasons(reasons) -> list[str]:
        if isinstance(reasons, str):
            reasons = [r for r in reasons.replace("\n", "|").split("|")]
        out = [str(r).strip() for r in (reasons or []) if str(r).strip()]
        for r in out:
            if len(r) > MAX_REASON_CHARS:
                raise HubError(f"Keep each reason under {MAX_REASON_CHARS} characters")
        return out

    def _validate_decision(self, action: str, thesis: str, conviction,
                           reasons=None) -> int | None:
        if action not in TRADE_ACTIONS + NOTE_ACTIONS:
            raise HubError(f"Unknown action {action!r}")
        reasons = self.clean_reasons(reasons)
        if action in TRADE_ACTIONS:
            if len(reasons) != REASONS_REQUIRED:
                raise HubError(f"Give exactly {REASONS_REQUIRED} reasons for this "
                               f"{'sale' if action in ('trim', 'sell') else 'purchase'} — "
                               "e.g. market leader · revenue growth · buying opportunity")
        elif not reasons and len((thesis or "").strip()) < MIN_THESIS_CHARS:
            raise HubError("Give at least one reason (or a short note) — every decision is "
                           "on the record")
        if conviction in (None, ""):
            return None
        c = int(conviction)
        if not 1 <= c <= 5:
            raise HubError("Conviction must be 1–5")
        return c

    def _insert_decision(self, **d) -> int:
        cols = ", ".join(d)
        qs = ", ".join("?" for _ in d)
        with self.ledger._conn() as c:
            cur = c.execute(f"INSERT INTO decisions ({cols}) VALUES ({qs})", tuple(d.values()))
            return int(cur.lastrowid)

    def note(self, actor: Actor, portfolio: str, symbol: str, action: str, thesis: str = "",
             conviction=None, target_price=None, stop_price=None, horizon: str = "",
             name: str = "", reasons=None) -> int:
        """Log a non-trade decision: hold / watch / avoid."""
        self.require(actor, portfolio)
        if action not in NOTE_ACTIONS:
            raise HubError("Use buy/sell for trades; notes are hold, watch or avoid")
        conv = self._validate_decision(action, thesis, conviction, reasons)
        return self._insert_decision(
            portfolio=portfolio, symbol=symbol.upper(), name=name, action=action,
            status="noted", thesis=(thesis or "").strip(), conviction=conv,
            reasons=json.dumps(self.clean_reasons(reasons)),
            target_price=_opt_float(target_price), stop_price=_opt_float(stop_price),
            horizon=horizon, author_name=actor.name, author_email=actor.email,
            created_at=_now())

    def decisions(self, portfolio: str | None = None, symbol: str | None = None,
                  limit: int = 200) -> list[dict]:
        q, args = "SELECT * FROM decisions WHERE 1=1", []
        if portfolio:
            q += " AND portfolio=?"
            args.append(portfolio)
        if symbol:
            q += " AND symbol=?"
            args.append(symbol.upper())
        with self.ledger._conn() as c:
            rows = [dict(r) for r in c.execute(q + " ORDER BY id DESC LIMIT ?", (*args, limit))]
        return [self._decode(r) for r in rows]

    @staticmethod
    def _decode(row: dict) -> dict:
        try:
            row["reasons"] = json.loads(row.get("reasons") or "[]")
        except ValueError:
            row["reasons"] = []
        return row

    def decision(self, decision_id: int) -> dict:
        with self.ledger._conn() as c:
            r = c.execute("SELECT * FROM decisions WHERE id=?", (decision_id,)).fetchone()
        if not r:
            raise HubError(f"No decision #{decision_id}")
        return self._decode(dict(r))

    def attach_episode(self, decision_id: int, job_dir: str) -> None:
        with self.ledger._conn() as c:
            c.execute("UPDATE decisions SET episode_dir=? WHERE id=?", (job_dir, decision_id))

    # ── Trading ──────────────────────────────────────────────────────────────
    def _snap(self, query: str, manual: dict | None) -> md.Snapshot:
        if manual:
            return md.manual_snapshot(manual.get("symbol") or query, manual.get("name", ""),
                                      _opt_float(manual.get("price")),
                                      kind=manual.get("kind", "stock"),
                                      sector=manual.get("sector", ""),
                                      coupon=_opt_float(manual.get("coupon")),
                                      maturity=manual.get("maturity") or None)
        return md.get_any_snapshot(query)

    def _order(self, portfolio: str, snap: md.Snapshot, amount, direction: int, tag: str,
               dry_run: bool, leverage: float = 1.0, units=None):
        kw = md.order_kwargs(snap)
        at = kw["asset_type"]
        qty = _opt_float(units) if at == "forex" else None
        amt = None
        if qty is None:
            amt = _opt_float(amount) or rules.size_position(self.ledger, portfolio, snap, tag=tag,
                                                            direction=direction,
                                                            leverage=leverage)
            if not amt or amt <= 0:
                raise HubError("No cash or room left for this position")
        res = self.ledger.buy(portfolio, symbol=snap.ticker, name=snap.name, price=snap.price,
                              amount=amt, quantity=qty, sector=snap.sector, tag=tag,
                              direction=direction, leverage=float(leverage or 1),
                              dry_run=dry_run, **kw)
        return res, at

    def preview_buy(self, actor: Actor, portfolio: str, query: str, amount=None,
                    direction: int = 1, tag: str = "core", snap: md.Snapshot | None = None,
                    leverage: float = 1.0, units=None, manual: dict | None = None) -> dict:
        self.require(actor, portfolio)
        snap = snap or self._snap(query, manual)
        try:
            res, at = self._order(portfolio, snap, amount, direction, tag, True, leverage, units)
        except (rules.RuleViolation, LedgerError, HubError) as e:
            return {"ok": False, "error": str(e), "symbol": snap.ticker, "price": snap.price}
        nav = self.ledger.nav(portfolio)
        existing = self.ledger.find_open(portfolio, snap.ticker)
        from iff.ledger import exposure
        cur = exposure(existing) if existing else 0.0
        lev = float(leverage or 1) if at in ("forex", "commodity") else 1.0
        notional = res.amount * lev
        out = {"ok": True, "symbol": snap.ticker, "name": snap.name, "asset_type": at,
               "price": res.price, "quantity": res.quantity, "amount": res.amount,
               "notional": notional, "leverage": lev,
               "weight_after": (cur + notional) / nav if nav else None,
               # free cash after the trade: a short adds its proceeds but locks them
               # plus margin as collateral, so free cash goes DOWN by the margin
               "cash_after": self.ledger.cash_breakdown(portfolio)["free"] + (
                   -res.amount * config.SHORT_MARGIN_REQUIREMENT
                   if direction == -1 and at in ("stock", "etf") else res.cash_delta),
               "add_on": res.added_to_existing,
               "side": "short" if direction == -1 else "long"}
        if at == "forex":
            x = snap.extra or {}
            cr = self.ledger.carry_rate(x.get("base", ""), x.get("quote", ""))
            if cr is not None:
                out["carry_per_year"] = direction * notional * cr
                out["carry_rate"] = cr * direction
        if at in ("forex", "commodity"):
            out["pnl_per_1pct"] = notional * 0.01
            stop = config.PORTFOLIOS[portfolio].risk_limits.get("forex_stop_out", 0.5)
            out["stop_out_move"] = -stop / lev        # adverse move that triggers stop-out
        if at == "bond":
            x = snap.extra or {}
            out["annual_coupon"] = res.quantity * (x.get("coupon") or 0)
        if direction == -1 and at in ("stock", "etf"):
            out["borrow_cost_per_year"] = res.amount * config.DEFAULT_BORROW_RATE
        return out

    def buy(self, actor: Actor, portfolio: str, query: str, thesis: str = "", amount=None,
            conviction=None, target_price=None, stop_price=None, horizon: str = "",
            direction: int = 1, tag: str = "core", snap: md.Snapshot | None = None,
            leverage: float = 1.0, units=None, manual: dict | None = None,
            reasons=None) -> dict:
        self.require(actor, portfolio)
        conv = self._validate_decision("buy", thesis, conviction, reasons)
        reasons = self.clean_reasons(reasons)
        snap = snap or self._snap(query, manual)
        res, at = self._order(portfolio, snap, amount, direction, tag, False, leverage, units)
        short = direction == -1 and at in ("stock", "etf")
        action = "add" if res.added_to_existing else ("short" if short else "buy")
        did = self._insert_decision(
            portfolio=portfolio, symbol=snap.ticker, name=snap.name, action=action,
            status="executed", thesis=(thesis or "").strip(), conviction=conv,
            reasons=json.dumps(reasons),
            target_price=_opt_float(target_price), stop_price=_opt_float(stop_price),
            horizon=horizon, quantity=res.quantity, price=res.price, amount=res.amount,
            trade_id=self.ledger.last_trade_id(), author_name=actor.name,
            author_email=actor.email, created_at=_now())
        with self.ledger._conn() as c:   # the latest reasons/notes live on the position too
            c.execute("UPDATE positions SET thesis=?, reasons=? WHERE id=?",
                      ((thesis or "").strip(), json.dumps(reasons), res.position_id))
        self.remove_watch(actor, portfolio, snap.ticker, missing_ok=True)
        return {"decision_id": did, "action": action, "symbol": snap.ticker, "name": snap.name,
                "asset_type": at, "quantity": res.quantity, "price": res.price,
                "amount": res.amount, "reasons": reasons,
                "leverage": float(leverage or 1) if at in ("forex", "commodity") else 1}

    def sell(self, actor: Actor, portfolio: str, symbol: str, thesis: str = "",
             fraction: float | None = None, quantity: float | None = None,
             price: float | None = None, conviction=None, dry_run: bool = False,
             reasons=None) -> dict:
        """Sell / cover all (fraction=1), trim (0<fraction<1) or a set quantity."""
        self.require(actor, portfolio)
        pos = self.ledger.find_open(portfolio, symbol.upper())
        if not pos:
            raise HubError(f"No open {symbol.upper()} position in "
                           f"{config.PORTFOLIOS[portfolio].name}")
        conv = None if dry_run else self._validate_decision("sell", thesis, conviction, reasons)
        if quantity is None:
            f = 1.0 if fraction in (None, "") else float(fraction)
            if not 0 < f <= 1:
                raise HubError("Fraction must be between 0 and 1")
            quantity = pos["quantity"] * f
        if price is None:
            if (pos.get("price_source") or "market") == "manual":
                price = pos["last_price"] or pos["entry_price"]
            else:
                price = md.get_last_prices([pos["symbol"]]).get(pos["symbol"])
            if not price:
                raise HubError(f"No market price for {pos['symbol']}; enter a price")
        r = self.ledger.sell(portfolio, pos["symbol"], float(price), float(quantity),
                             note="hub", dry_run=dry_run)
        short = (pos.get("direction") or 1) == -1 and pos["asset_type"] in ("stock", "etf")
        action = ("cover" if short else "sell") if r.closed else ("trim-cover" if short else "trim")
        out = {"symbol": r.symbol, "quantity": r.quantity, "price": r.price,
               "proceeds": r.cash_delta, "realized": r.realized, "action": action}
        if dry_run:
            return out
        out["decision_id"] = self._insert_decision(
            portfolio=portfolio, symbol=pos["symbol"], name=pos["name"],
            action="sell" if action in ("sell", "cover") else "trim",
            status="executed", thesis=(thesis or "").strip(), conviction=conv,
            reasons=json.dumps(self.clean_reasons(reasons)), quantity=r.quantity,
            price=r.price, amount=r.cash_delta, trade_id=self.ledger.last_trade_id(),
            author_name=actor.name, author_email=actor.email, created_at=_now())
        return out

    def set_price(self, actor: Actor, portfolio: str, symbol: str, price) -> None:
        self.require(actor, portfolio)
        self.ledger.set_price(portfolio, symbol, float(price))

    # ── Watchlist ────────────────────────────────────────────────────────────
    def watchlist(self, portfolio: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM watchlist", []
        if portfolio:
            q += " WHERE portfolio=?"
            args.append(portfolio)
        with self.ledger._conn() as c:
            return [dict(r) for r in c.execute(q + " ORDER BY added_at DESC", args)]

    def add_watch(self, actor: Actor, portfolio: str, symbol: str, note: str = "",
                  target_entry=None, name: str = "") -> None:
        self.require(actor, portfolio)
        with self.ledger._conn() as c:
            c.execute("INSERT OR REPLACE INTO watchlist VALUES (?,?,?,?,?,?,?)",
                      (portfolio, symbol.upper(), name, note, _opt_float(target_entry),
                       actor.name, _now()))

    def remove_watch(self, actor: Actor, portfolio: str, symbol: str,
                     missing_ok: bool = False) -> None:
        self.require(actor, portfolio)
        with self.ledger._conn() as c:
            cur = c.execute("DELETE FROM watchlist WHERE portfolio=? AND symbol=?",
                            (portfolio, symbol.upper()))
        if not cur.rowcount and not missing_ok:
            raise HubError(f"{symbol.upper()} is not on the watchlist")

    # ── Overview ─────────────────────────────────────────────────────────────
    def overview(self, actor: Actor) -> dict:
        mgrs = self.managers()
        mine = set(self.portfolios_for(actor))
        board = self.ledger.scoreboard()
        out = []
        for b in board:
            k = b["key"]
            spec = config.PORTFOLIOS[k]
            out.append({**b, "manager": mgrs[k], "can_trade": k in mine,
                        "objective": spec.objective, "allowed_assets": list(spec.allowed_assets),
                        "holdings": self.ledger.holdings(k),
                        "history": [{"d": r["nav_date"], "nav": r["nav"],
                                     "bench": r["benchmark_nav"]}
                                    for r in self.ledger.nav_history(k)],
                        "watchlist": self.watchlist(k), "allow_short": spec.allow_short,
                        "cash_detail": self.ledger.cash_breakdown(k),
                        "sectors": self.ledger.sector_breakdown(k),
                        "analytics": self.ledger.analytics(k),
                        "max_leverage": spec.risk_limits.get("forex_max_leverage", 1.0)})
        return {"portfolios": out, "decisions": self.decisions(limit=50),
                "fx_rates": self.ledger.fx_rates(),
                "me": {"name": actor.name, "email": actor.email, "is_admin": actor.is_admin,
                       "portfolios": sorted(mine)}}
