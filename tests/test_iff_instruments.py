# ──────────────────────────────────────────────────────────────────────────────
# File:     tests/test_iff_instruments.py
# Created:  2026-12-01 08:55 UTC
# Updated:  2026-12-01 08:55 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Offline tests: short sales, AUD/JPY with carry + leverage + stop-out,
#           high-yield bonds, IPOs, analytics, Investment Hub (permissions,
#           decisions, watchlist) and the hub web API.
# ──────────────────────────────────────────────────────────────────────────────
import json
from datetime import timedelta

import pytest

from iff import config, rules
from iff.hub import Actor, Hub, HubError, PermissionDenied
from iff.ledger import Ledger, LedgerError, position_value
from iff.market_data import Snapshot, manual_snapshot

INCEPTION = config.INCEPTION_DATE
D = lambda n: INCEPTION + timedelta(days=n)


class FakeFeed:
    def __init__(self):
        self.prices, self.divs, self.cy = {}, {}, 0.0
        self.ratios = {"SPY": 1.0, "AGG": 1.0}

    def last_prices(self, symbols):
        return {s: self.prices[s] for s in symbols if s in self.prices}

    def dividends(self, symbol):
        return self.divs.get(symbol, {})

    def total_return_ratio(self, symbol, base_day, day):
        return self.ratios.get(symbol)

    def cash_yield(self):
        return self.cy


@pytest.fixture
def led(tmp_path):
    lg = Ledger(tmp_path / "t.db", feed=FakeFeed())
    lg.init_portfolios()
    for ccy, r in (("AUD", 0.036), ("JPY", 0.0075), ("USD", 0.0375)):
        lg.set_fx_rate(ccy, r)
    return lg


AUDJPY = {"base": "AUD", "quote": "JPY", "base_usd": 0.66, "quote_usd": 0.66 / 100.0}


# ── Short sales ──────────────────────────────────────────────────────────────
def test_short_sale_lifecycle(led):
    r = led.buy("aggressive", symbol="XYZ", name="XYZ", asset_type="stock", price=50.0,
                amount=2500, direction=-1, borrow_rate=0.02, trade_date=INCEPTION)
    assert r.quantity == pytest.approx(50)
    assert led.portfolio("aggressive")["cash"] == pytest.approx(102_500)   # proceeds in
    assert led.nav("aggressive") == pytest.approx(100_000)                  # NAV unchanged
    led.feed.prices["XYZ"] = 40.0
    led.feed.divs["XYZ"] = {D(5).isoformat(): 0.50}
    rep = led.mark(as_of=D(10))
    h = led.holdings("aggressive")[0]
    assert h["side"] == "short"
    assert h["unrealized"] == pytest.approx(500)                # sold 50, worth 40
    inc = h["income_detail"]
    assert inc["short_dividend"] == pytest.approx(-25)          # 0.50 × 50 owed
    assert inc["borrow_fee"] == pytest.approx(-(50 * 40 * 0.02 * 10 / 365), abs=0.01)
    assert any(a["kind"] == "borrow_fee" for a in rep["accruals"])
    s = led.sell("aggressive", "XYZ", 40.0)
    assert s.side == "cover" and s.realized == pytest.approx(500)
    assert s.cash_delta == pytest.approx(-2000)


def test_short_not_allowed_outside_aggressive(led):
    with pytest.raises(rules.RuleViolation):
        led.buy("growth", symbol="XYZ", name="XYZ", asset_type="stock", price=50, amount=1000,
                direction=-1)


def test_short_cap(led):
    with pytest.raises(rules.RuleViolation):
        led.buy("aggressive", symbol="XYZ", name="XYZ", asset_type="stock", price=50,
                amount=11000, direction=-1)     # > 10% of NAV


# ── AUD/JPY: 3,000 units, carry, capital P&L, leverage ──────────────────────
def test_audjpy_3000_units_carry_and_capital(led):
    r = led.buy("aggressive", symbol="AUDJPY=X", name="AUD/JPY", asset_type="forex",
                price=100.0, quantity=3000, fx=AUDJPY, trade_date=INCEPTION)
    assert r.amount == pytest.approx(3000 * 0.66)                # unlevered collateral
    # 30 days later: AUD/JPY 102, AUD/USD 0.67, so JPY/USD = 0.67/102
    led.feed.prices.update({"AUDJPY=X": 102.0, "AUDUSD=X": 0.67})
    led.mark(as_of=D(30))
    rep = led.position_report("aggressive", "AUDJPY=X")
    assert rep["fx"]["pnl_in_quote"] == pytest.approx(3000 * 2)            # +6,000 JPY
    assert rep["unrealized"] == pytest.approx(6000 * 0.67 / 102, abs=0.01)
    carry = 3000 * (0.036 - 0.0075) * 30 / 365 * 0.67
    assert rep["income_detail"]["fx_carry"] == pytest.approx(carry, abs=0.01)
    assert rep["total_pl"] == pytest.approx(rep["unrealized"] + carry, abs=0.02)
    # carry is not double-booked on a second run the same day
    led.mark(as_of=D(30))
    assert led.position_report("aggressive", "AUDJPY=X")["income_detail"]["fx_carry"] == \
        pytest.approx(carry, abs=0.01)


def test_short_audjpy_pays_carry(led):
    led.buy("aggressive", symbol="AUDJPY=X", name="AUD/JPY", asset_type="forex", price=100.0,
            quantity=3000, fx=AUDJPY, direction=-1, trade_date=INCEPTION)
    led.feed.prices.update({"AUDJPY=X": 100.0, "AUDUSD=X": 0.66})
    led.mark(as_of=D(10))
    inc = led.position_report("aggressive", "AUDJPY=X")["income_detail"]
    assert inc["fx_carry"] < 0


def test_leverage_10x_margin_notional_and_stop_out(led):
    # $3,000 margin at 10x → $30,000 notional = 45,454.55 AUD
    r = led.buy("aggressive", symbol="AUDJPY=X", name="AUD/JPY", asset_type="forex",
                price=100.0, amount=3000, leverage=10, fx=AUDJPY, trade_date=INCEPTION)
    assert r.amount == pytest.approx(3000)
    assert r.quantity * 0.66 == pytest.approx(30_000, abs=1)
    assert led.portfolio("aggressive")["cash"] == pytest.approx(97_000)
    # 1% move ≈ $300 = 10% of margin
    led.feed.prices.update({"AUDJPY=X": 101.0, "AUDUSD=X": 0.66 * 1.01})
    led.mark(as_of=D(1))
    pos = led.find_open("aggressive", "AUDJPY=X")
    assert position_value(pos, None) - 3000 == pytest.approx(300, rel=0.02)
    # −6% move loses ~60% of margin → automatic stop-out
    led.feed.prices.update({"AUDJPY=X": 94.0, "AUDUSD=X": 0.66 * 0.94})
    rep = led.mark(as_of=D(2))
    assert rep["stop_outs"] and rep["stop_outs"][0]["symbol"] == "AUDJPY=X"
    assert led.find_open("aggressive", "AUDJPY=X") is None
    assert led.trades("aggressive", 1)[0]["side"] == "stop_out"


def test_leverage_limits(led):
    with pytest.raises(rules.RuleViolation):            # 20x > 10x max
        led.buy("aggressive", symbol="AUDJPY=X", name="AUD/JPY", asset_type="forex",
                price=100.0, amount=1000, leverage=20, fx=AUDJPY)
    with pytest.raises(rules.RuleViolation):            # margin 11% > 10% cap
        led.buy("aggressive", symbol="AUDJPY=X", name="AUD/JPY", asset_type="forex",
                price=100.0, amount=11000, leverage=5, fx=AUDJPY)


def test_sizing_forex_margin_at_10x(led):
    s = Snapshot(ticker="AUDJPY=X", name="AUD/JPY", quote_type="FOREX", as_of="x", price=100,
                 extra=AUDJPY)
    assert rules.size_position(led, "aggressive", s, leverage=10) == pytest.approx(3000)


# ── Bonds & IPOs ─────────────────────────────────────────────────────────────
def test_bond_coupon_accrual_and_maturity(led):
    snap = manual_snapshot("ACME31", "Acme 8.5% 2031", 96.0, kind="bond", coupon=8.5,
                           maturity=D(60).isoformat())
    from iff.market_data import order_kwargs
    r = led.buy("aggressive", symbol=snap.ticker, name=snap.name, price=snap.price,
                amount=4800, trade_date=INCEPTION, **order_kwargs(snap))
    assert r.quantity == pytest.approx(5000)                    # $5,000 face at 96
    led.set_price("aggressive", "ACME31", 97.5)
    led.mark(as_of=D(30))
    rep = led.position_report("aggressive", "ACME31")
    assert rep["income_detail"]["coupon"] == pytest.approx(5000 * 0.085 * 30 / 365, abs=0.01)
    assert rep["unrealized"] == pytest.approx(5000 * 0.015)
    led.mark(as_of=D(61))                                       # matures at par
    assert led.find_open("aggressive", "ACME31") is None
    closed = led.position_report("aggressive", "ACME31")
    assert closed["realized"] == pytest.approx(200)             # 5,000 − 4,800
    assert closed["income_detail"]["coupon"] == pytest.approx(5000 * 0.085 * 60 / 365, abs=0.02)


def test_bonds_only_in_aggressive(led):
    with pytest.raises(rules.RuleViolation):
        led.buy("income", symbol="B", name="B", asset_type="bond", price=95, amount=1000,
                bond={"coupon": 0.08, "maturity": "2030-01-01"})


def test_ipo_manual_then_market_takes_over(led):
    led.buy("aggressive", symbol="NEWCO", name="NewCo", asset_type="stock", price=18.0,
            amount=2700, tag="ipo", price_source="manual", trade_date=INCEPTION)
    rep = led.mark(as_of=D(1))
    assert "NEWCO" not in rep["missing_prices"]                 # manual: no false alarm
    led.feed.prices["NEWCO"] = 24.0                             # it lists
    led.mark(as_of=D(2))
    pos = led.find_open("aggressive", "NEWCO")
    assert pos["price_source"] == "market" and pos["last_price"] == 24.0
    with pytest.raises(rules.RuleViolation):                    # IPO cap 3%
        led.buy("aggressive", symbol="NEWCO2", name="x", asset_type="stock", price=10,
                amount=4000, tag="ipo")


def test_no_short_options(led):
    with pytest.raises(LedgerError):
        led.buy("aggressive", symbol="O1", name="o", asset_type="option", price=1, quantity=1,
                direction=-1, option={"underlying": "X", "option_type": "call", "strike": 1,
                                      "expiry": "2030-01-01"})


# ── Analytics ─────────────────────────────────────────────────────────────────
def test_analytics_returns_and_monthly_income(led):
    led.buy("income", symbol="O", name="Realty Income", asset_type="stock", price=60.0,
            amount=3000, sector="Real Estate", trade_date=INCEPTION)
    led.feed.prices["O"] = 60.0
    led.feed.divs["O"] = {D(14).isoformat(): 0.27, D(45).isoformat(): 0.27}
    for n in range(0, 50, 7):
        led.feed.prices["O"] = 60.0 + n * 0.1
        led.mark(as_of=D(n))
    led.feed.prices["O"] = 66.0
    led.mark(as_of=D(50))
    a = led.analytics("income")
    months = {m["month"]: m for m in a["monthly_income"]}
    assert months["2026-12"]["dividend"] == pytest.approx(13.5)
    assert months["2027-01"]["dividend"] == pytest.approx(13.5)
    assert a["cost_basis"] == pytest.approx(3000)
    assert a["unrealized_gains"] == pytest.approx(300)
    assert a["returns"]["1M"]["portfolio"] is not None
    assert a["returns"]["3M"]["portfolio"] is None and "needs" in a["returns"]["3M"]["note"]
    assert a["returns"]["Since inception"]["portfolio"] == pytest.approx(a["nav"] / 100_000 - 1)


# ── Investment Hub ───────────────────────────────────────────────────────────
ADMIN = Actor("Admin", "admin@x.com", True)
PM = Actor("Pat Manager", "pat@x.com", False)
OTHER = Actor("Nobody", "nobody@x.com", False)


def test_hub_permissions_decisions_and_watchlist(led):
    hub = Hub(led)
    hub.set_manager("aggressive", "Pat Manager", "Pat@X.com", "Aggressive PM")
    assert hub.portfolios_for(PM) == ["aggressive"]
    assert not hub.can_access(OTHER)
    snap = Snapshot(ticker="XYZ", name="XYZ", quote_type="EQUITY", as_of="x", price=50.0)
    with pytest.raises(PermissionDenied):
        hub.buy(PM, "growth", "XYZ", "A thesis that is long enough.", snap=snap, reasons=["Market leader", "Revenue growth", "Buying opportunity"])
    with pytest.raises(HubError):                                   # needs exactly 3 reasons
        hub.buy(PM, "aggressive", "XYZ", "notes", snap=snap, reasons=["only one"])
    prev = hub.preview_buy(PM, "aggressive", "XYZ", snap=snap, direction=-1)
    assert prev["ok"] and prev["side"] == "short" and prev["borrow_cost_per_year"] > 0
    r = hub.buy(PM, "aggressive", "XYZ", "Overvalued; margins compressing next two quarters.",
                snap=snap, direction=-1, conviction=4, target_price=35,
                reasons=["Overvalued", "Margins compressing", "Insider selling"])
    assert r["action"] == "short"
    hub.add_watch(PM, "aggressive", "ABC", "wait for pullback", 20)
    assert hub.watchlist("aggressive")[0]["symbol"] == "ABC"
    hub.note(PM, "aggressive", "ABC", "watch", "", reasons=["Waiting for earnings"])
    led.feed.prices["XYZ"] = 45.0
    with pytest.raises(HubError):
        hub.sell(PM, "aggressive", "XYZ", "no reasons", fraction=1, price=45.0)
    s = hub.sell(PM, "aggressive", "XYZ", "Target nearly hit; locking in gains now.",
                 fraction=1, price=45.0,
                 reasons=["Target reached", "Short squeeze risk", "Better shorts elsewhere"])
    assert s["action"] == "cover" and s["realized"] == pytest.approx(r["quantity"] * 5, abs=0.01)
    decs = hub.decisions("aggressive")
    assert [d["action"] for d in decs][:3] == ["sell", "watch", "short"]
    assert decs[2]["reasons"] == ["Overvalued", "Margins compressing", "Insider selling"]
    ov = hub.overview(PM)
    assert ov["me"]["portfolios"] == ["aggressive"]
    agg = next(p for p in ov["portfolios"] if p["key"] == "aggressive")
    assert agg["can_trade"] and "analytics" in agg


def test_hub_forex_preview_shows_leverage_math(led):
    hub = Hub(led)
    snap = Snapshot(ticker="AUDJPY=X", name="AUD/JPY", quote_type="FOREX", as_of="x",
                    price=100.0, extra=AUDJPY)
    p = hub.preview_buy(ADMIN, "aggressive", "AUD/JPY", snap=snap, amount=3000, leverage=10)
    assert p["ok"] and p["notional"] == pytest.approx(30_000, abs=1)
    assert p["pnl_per_1pct"] == pytest.approx(300, abs=0.1)
    assert p["stop_out_move"] == pytest.approx(-0.05)
    assert p["carry_per_year"] == pytest.approx(30_000 * (0.036 - 0.0075), abs=1)
    u = hub.preview_buy(ADMIN, "aggressive", "AUD/JPY", snap=snap, units=3000)
    assert u["quantity"] == 3000 and u["amount"] == pytest.approx(1980)


# ── Hub web API ──────────────────────────────────────────────────────────────
def test_hub_web_api(tmp_path, monkeypatch):
    pytest.importorskip("flask_login")
    from flask import Flask
    from flask_login import LoginManager, UserMixin, login_user

    from iff import hub_web, web

    lg = Ledger(tmp_path / "w.db", feed=FakeFeed())
    monkeypatch.setattr(web, "_ledger", lambda: lg)
    monkeypatch.setattr(hub_web, "_ledger", lambda: lg)
    Hub(lg).set_manager("aggressive", "Pat", "pat@x.com")

    class U(UserMixin):
        def __init__(self, email, admin):
            self.id, self.email, self.name, self.is_admin = email, email, email, admin

    users = {"pat@x.com": U("pat@x.com", False), "eve@x.com": U("eve@x.com", False)}
    app = Flask(__name__)
    app.secret_key = "t"
    lm = LoginManager(app)
    lm.user_loader(lambda uid: users.get(uid))
    app.register_blueprint(web.iff_bp)
    app.register_blueprint(hub_web.hub_bp)

    @app.route("/_login/<email>")
    def _login(email):
        login_user(users[email])
        return "ok"

    c = app.test_client()
    c.get("/_login/eve@x.com")
    assert c.get("/api/hub/overview").status_code == 403          # not a manager
    c = app.test_client()
    c.get("/_login/pat@x.com")
    ov = json.loads(c.get("/api/hub/overview").data)
    assert ov["me"]["portfolios"] == ["aggressive"]
    # manual IPO buy through the API
    body = {"portfolio": "aggressive", "query": "NEWCO", "ipo": True, "amount": 2000,
            "thesis": "Category leader at a reasonable IPO valuation.",
            "reasons": ["Category leader", "Reasonable IPO valuation", "Strong backers"],
            "manual": {"symbol": "NEWCO", "name": "NewCo", "price": 20}}
    assert json.loads(c.post("/api/hub/preview", json=body).data)["ok"]
    r = c.post("/api/hub/buy", json=body)
    assert r.status_code == 200, r.data
    assert c.post("/api/hub/buy", json={**body, "portfolio": "growth"}).status_code == 403
    rep = json.loads(c.get("/api/hub/position?portfolio=aggressive&symbol=NEWCO").data)
    assert rep["position"]["tag"] == "ipo"
    assert c.post("/api/hub/fx-rates", json={"currency": "AUD", "rate": 0.04}).status_code == 403
    assert c.get("/api/hub/decisions.csv").status_code == 200
    assert c.post("/api/hub/managers", json={"portfolio": "income", "name": "x"}).status_code == 403


def test_hub_template_parses():
    from pathlib import Path

    from jinja2 import Environment
    src = (Path(__file__).resolve().parent.parent / "iff" / "templates" / "iff_hub.html").read_text()
    Environment().parse(src)


# ── Commodities (Maverick only; commodity ETFs also in Builder) ───────────
def test_commodity_gold_long_5x_and_crude_short(led):
    r = led.buy("aggressive", symbol="GC=F", name="Gold", asset_type="commodity", price=3600.0,
                amount=3000, leverage=5, trade_date=INCEPTION)
    assert r.amount == pytest.approx(3000, abs=0.1)             # margin (rounded down)
    assert r.quantity == pytest.approx(3000 * 5 / 3600, abs=1e-4)
    led.feed.prices["GC=F"] = 3672.0                            # +2% → +10% on margin
    led.mark(as_of=D(1))
    g = led.find_open("aggressive", "GC=F")
    assert position_value(g, None) - g["cost_basis"] == pytest.approx(300, abs=0.5)
    s = led.buy("aggressive", symbol="CL=F", name="Crude Oil", asset_type="commodity",
                price=80.0, amount=2000, leverage=2, direction=-1, trade_date=INCEPTION)
    led.feed.prices["CL=F"] = 76.0                              # −5% → short gains $200
    led.mark(as_of=D(2))
    rep = led.position_report("aggressive", "CL=F")
    assert rep["unrealized"] == pytest.approx(s.quantity * 4, abs=0.01)
    assert rep["margin"]["notional_usd"] == pytest.approx(4000)
    out = led.sell("aggressive", "CL=F", 76.0)
    assert out.realized == pytest.approx(200, abs=0.5)


def test_commodity_limits_and_stop_out(led):
    with pytest.raises(rules.RuleViolation):                    # 10x > 5x cap
        led.buy("aggressive", symbol="GC=F", name="Gold", asset_type="commodity", price=3600,
                amount=1000, leverage=10)
    with pytest.raises(rules.RuleViolation):                    # futures: aggressive only
        led.buy("growth", symbol="GC=F", name="Gold", asset_type="commodity", price=3600,
                amount=1000)
    led.buy("aggressive", symbol="NG=F", name="Natural gas", asset_type="commodity", price=4.0,
            amount=3000, leverage=5, trade_date=INCEPTION)
    led.feed.prices["NG=F"] = 3.5                               # −12.5% × 5 = −62% of margin
    rep = led.mark(as_of=D(1))
    assert rep["stop_outs"][0]["symbol"] == "NG=F"


def test_commodity_etf_growth_and_aggressive_only(led):
    gld = Snapshot(ticker="GLD", name="SPDR Gold", quote_type="ETF", as_of="x", price=340.0,
                   sector="Commodities Focused", category="Commodities Focused")
    fits = {f.key: f for f in rules.score_fit(gld)}
    assert not fits["income"].eligible and not fits["growth_income"].eligible
    assert fits["growth"].eligible and fits["aggressive"].eligible
    with pytest.raises(rules.RuleViolation):
        led.buy("income", symbol="GLD", name="GLD", asset_type="etf", price=340, amount=2000,
                sector="Commodities Focused")
    led.buy("growth", symbol="GLD", name="GLD", asset_type="etf", price=340, amount=2000,
            sector="Commodities Focused")


def test_parse_commodities():
    from iff.market_data import parse_instrument
    assert parse_instrument("gold")["symbol"] == "GC=F"
    assert parse_instrument("Crude Oil")["symbol"] == "CL=F"
    assert parse_instrument("ZC=F")["asset_type"] == "commodity"


# ── Disclaimers are guaranteed on every video ───────────────────────────────
def test_disclaimers_enforced_on_episode_and_every_short():
    from iff import compliance
    from iff.scriptwriter import Segment, ShortScript, VideoScript
    segs = [Segment(key=k, heading=h, narration=("Welcome back to Investing For Your Future. "
                                                 "I'm Avery Stone. Story." if k == "cold_open"
                                                 else "Text."), on_screen=[])
            for k, h in config.SEGMENTS]
    sc = VideoScript(title="t", description="d", tags=[], thumbnail_text="x",
                     thumbnail_subtext="y", segments=segs, pinned_comment="?",
                     shorts=[ShortScript(title="s", narration="Hook.", on_screen=[])] * 1)
    fixes = compliance.enforce_disclaimers(sc)
    assert len(fixes) == 3
    cold = sc.segments[0].narration
    assert "for education" in cold and config.CHANNEL_MISSION in cold
    assert config.DISCLAIMER_SPOKEN in sc.segments[-1].narration
    assert sc.shorts[0].narration.endswith(config.DISCLAIMER_SHORT_SPOKEN)
    assert compliance.enforce_disclaimers(sc) == []            # idempotent
    assert "EDUCATIONAL PURPOSES ONLY" in compliance.description_header()
    assert "educational purposes only" in config.DISCLAIMER_SPOKEN.lower()



def test_reasons_shown_on_position_and_csv(led):
    hub = Hub(led)
    snap = Snapshot(ticker="NVDA", name="NVIDIA", quote_type="EQUITY", as_of="x", price=180.0,
                    sector="Technology")
    hub.buy(ADMIN, "growth", "NVDA", "", snap=snap, amount=4000,
            reasons=["Market leader", "Revenue growth", "Buying opportunity after CEO controversy"])
    h = led.holdings("growth")[0]
    assert h["reasons"][2] == "Buying opportunity after CEO controversy"
    assert led.position_report("growth", "NVDA")["position"]["reasons"][0] == "Market leader"
    with pytest.raises(HubError):                                  # reasons too long
        hub.buy(ADMIN, "growth", "NVDA", "", snap=snap, reasons=["x" * 200, "b", "c"])



# ── Position limits (10% per position for options, shorts, FX, bonds, special situations)
def test_ten_percent_limits_and_small_suggestions(led):
    lim = config.PORTFOLIOS["aggressive"].risk_limits
    for k in ("option_position_max", "short_position_max", "forex_margin_max",
              "bond_position_max", "special_situation_max"):
        assert lim[k] == 0.10, k
    # totals unchanged
    assert (lim["option_total_max"], lim["short_total_max"], lim["forex_total_max"],
            lim["bond_total_max"]) == (0.25, 0.25, 1.00, 0.30)
    # 10% short, 10% bond, 10% special situation are accepted…
    led.buy("aggressive", symbol="XYZ", name="XYZ", asset_type="stock", price=50,
            amount=10_000, direction=-1)
    led.buy("aggressive", symbol="HY1", name="HY bond", asset_type="bond", price=95,
            amount=10_000, bond={"coupon": 0.08, "maturity": "2031-01-01"})
    led.buy("aggressive", symbol="SPIN", name="Spin-off", asset_type="stock", price=20,
            amount=9_900, tag="special_situation")
    # …a full 10% FX margin at 10:1 = 100% notional, which fills the FX total
    led.buy("aggressive", symbol="AUDJPY=X", name="AUD/JPY", asset_type="forex",
            price=100.0, amount=9_900, leverage=10, fx=AUDJPY)
    with pytest.raises(rules.RuleViolation, match="Gross FX notional"):
        led.buy("aggressive", symbol="EURUSD=X", name="EUR/USD", asset_type="forex",
                price=1.1, amount=500, leverage=10,
                fx={"base": "EUR", "quote": "USD", "base_usd": 1.1, "quote_usd": 1.0})
    # suggested sizes stay modest
    opt = Snapshot(ticker="AAPL270115C00250000", name="c", quote_type="OPTION", as_of="x",
                   price=5.0)
    stock = Snapshot(ticker="ABC", name="ABC", quote_type="EQUITY", as_of="x", price=10.0)
    nav = led.nav("aggressive")
    assert rules.size_position(led, "aggressive", opt) == pytest.approx(nav * 0.02, abs=1)
    assert rules.size_position(led, "aggressive", stock, direction=-1) == \
        pytest.approx(nav * 0.03, abs=1)


def test_site_url_in_descriptions():
    from iff import compliance
    assert config.SITE_URL == "https://investing4thefuture.com"
    assert "🌐 Website: https://investing4thefuture.com" in \
        compliance.description_footer("NVDA", "The Builder Portfolio")
