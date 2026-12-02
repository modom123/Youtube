# ──────────────────────────────────────────────────────────────────────────────
# File:     tests/test_iff_ledger.py
# Created:  2026-12-01 04:40 UTC
# Updated:  2026-12-02 00:45 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Offline tests for the ledger, auto-update (mark), rules & sizing.
# ──────────────────────────────────────────────────────────────────────────────
from datetime import UTC, date, datetime, timedelta

import pytest

from iff import config, rules
from iff.ledger import Ledger, LedgerError, option_intrinsic, position_value
from iff.market_data import Snapshot

INCEPTION = config.INCEPTION_DATE


def _today() -> date:
    return datetime.now(UTC).date()


class FakeFeed:
    def __init__(self):
        self.prices = {}
        self.divs = {}
        self.ratios = {"SPY": 1.0, "AGG": 1.0}
        self.cy = 0.0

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
    feed = FakeFeed()
    lg = Ledger(tmp_path / "t.db", feed=feed)
    lg.init_portfolios()
    return lg


def snap(**kw):
    base = {"ticker": "TEST", "name": "Test Co", "quote_type": "EQUITY", "as_of": "2026-11-30",
            "price": 50.0}
    base.update(kw)
    return Snapshot(**base)


def test_init_creates_four_portfolios(led):
    board = led.scoreboard()
    assert {b["key"] for b in board} == set(config.PORTFOLIOS)
    assert all(b["nav"] == pytest.approx(100_000) for b in board)
    assert led.init_portfolios() == []  # idempotent


def test_buy_mark_dividend_and_benchmark(led):
    r = led.buy("income", symbol="O", name="Realty Income", asset_type="stock", price=60.0,
                amount=3000, sector="Real Estate", trade_date=INCEPTION)
    assert r.quantity == pytest.approx(50.0)
    assert led.portfolio("income")["cash"] == pytest.approx(97_000)

    led.feed.prices["O"] = 66.0
    led.feed.divs["O"] = {"2026-11-28": 0.27, "2026-12-15": 0.274}  # first is pre-purchase
    led.feed.ratios = {"SPY": 1.02, "AGG": 1.005}
    led.feed.cy = 0.0365
    rep = led.mark(as_of=INCEPTION + timedelta(days=20))

    assert rep["dividends"] == [{"portfolio": "income", "symbol": "O",
                                 "ex_date": "2026-12-15", "amount": 13.7}]
    perf = led.performance("income")
    interest = rep["interest"]["income"]
    assert interest == pytest.approx((97_000 + 13.7) * 0.0365 * 20 / 365, abs=0.01)
    assert perf["nav"] == pytest.approx(97_000 + 13.7 + interest + 50 * 66.0, abs=0.02)
    # 40/60 blend of SPY/AGG
    hist = led.nav_history("income")[-1]
    assert hist["benchmark_nav"] == pytest.approx(100_000 * (0.4 * 1.02 + 0.6 * 1.005))

    # Re-running the same day is idempotent (no double dividends)
    led.mark(as_of=INCEPTION + timedelta(days=20))
    assert led.income_to_date("income") == pytest.approx(13.7 + interest, abs=0.01)


def test_add_on_and_cap(led):
    led.buy("growth", symbol="NVDA", name="NVIDIA", asset_type="stock", price=100.0,
            amount=3000, sector="Technology")
    led.buy("growth", symbol="NVDA", name="NVIDIA", asset_type="stock", price=120.0,
            amount=1500, sector="Technology")
    pos = led.find_open("growth", "NVDA")
    assert pos["quantity"] == pytest.approx(30 + 12.5)
    assert pos["cost_basis"] == pytest.approx(4500)
    # Up to 20% of the portfolio in one position is allowed…
    led.buy("growth", symbol="NVDA", name="NVIDIA", asset_type="stock", price=120.0,
            amount=15000, sector="Technology")                # 19.5% in total
    with pytest.raises(rules.RuleViolation, match="cap is 20%"):
        led.buy("growth", symbol="NVDA", name="NVIDIA", asset_type="stock", price=120.0,
                amount=1000, sector="Technology")             # …but not past 20%


def test_options_only_in_aggressive_and_expiry_settles(led):
    exp = (_today() + timedelta(days=60)).isoformat()
    opt = {"underlying": "AAPL", "option_type": "call", "strike": 200.0, "expiry": exp}
    with pytest.raises(rules.RuleViolation):
        led.buy("growth", symbol="AAPL270115C00200000", name="AAPL call", asset_type="option",
                price=5.0, quantity=2, option=opt)
    r = led.buy("aggressive", symbol="AAPL270115C00200000", name="AAPL call",
                asset_type="option", price=5.0, quantity=3, option=opt)
    assert r.amount == pytest.approx(1500)
    # premium cap: 10% of NAV per option position
    with pytest.raises(rules.RuleViolation):
        led.buy("aggressive", symbol="AAPL270115C00210000", name="AAPL call 2",
                asset_type="option", price=40.0, quantity=3,
                option={**opt, "strike": 210.0})
    # Expire: underlying finishes at 212 → intrinsic 12 × 100 × 3 = 3,600
    led.feed.prices["AAPL"] = 212.0
    rep = led.mark(as_of=date.fromisoformat(exp) + timedelta(days=1))
    assert rep["expired"][0]["intrinsic"] == pytest.approx(12.0)
    assert led.find_open("aggressive", "AAPL270115C00200000") is None
    assert led.portfolio("aggressive")["cash"] == pytest.approx(100_000 - 1500 + 3600)


def test_short_dated_option_rejected(led):
    exp = (_today() + timedelta(days=7)).isoformat()
    with pytest.raises(rules.RuleViolation):
        led.buy("aggressive", symbol="X", name="x", asset_type="option", price=1.0, quantity=1,
                option={"underlying": "X", "option_type": "call", "strike": 1, "expiry": exp})


def test_forex_valuation_both_quote_styles():
    # quantity = base-currency units; cost_basis = USD margin/collateral
    long_eur = {"asset_type": "forex", "symbol": "EURUSD=X", "quantity": 5000,
                "entry_price": 1.10, "direction": 1, "cost_basis": 5500.0}
    assert position_value(long_eur, 1.21) == pytest.approx(5500 + 5000 * 0.11)
    short_eur = {**long_eur, "direction": -1}
    assert position_value(short_eur, 1.21) == pytest.approx(5500 - 5000 * 0.11)
    long_usdjpy = {"asset_type": "forex", "symbol": "USDJPY=X", "quantity": 5000,
                   "entry_price": 150.0, "direction": 1, "cost_basis": 5000.0}
    # USD up vs JPY: P&L = 5000 × 15 JPY, converted at 1/165
    assert position_value(long_usdjpy, 165.0) == pytest.approx(5000 + 5000 * 15 / 165)


def test_forex_only_in_aggressive(led):
    fx = {"base": "EUR", "quote": "USD", "base_usd": 1.1, "quote_usd": 1.0}
    with pytest.raises(rules.RuleViolation):
        led.buy("income", symbol="EURUSD=X", name="EUR/USD", asset_type="forex", price=1.1,
                amount=3000, fx=fx)
    r = led.buy("aggressive", symbol="EURUSD=X", name="EUR/USD", asset_type="forex",
                price=1.1, amount=3000, direction=-1, fx=fx)
    assert r.amount == pytest.approx(3000)
    assert r.quantity == pytest.approx(3000 / 1.1, abs=0.01)


def test_insufficient_cash(led):
    with pytest.raises(LedgerError):
        led.buy("income", symbol="BIG", name="Big", asset_type="stock", price=10, amount=200_000,
                enforce_rules=False)


def test_intrinsic():
    assert option_intrinsic("call", 100, 90) == 0
    assert option_intrinsic("put", 100, 90) == 10


def test_fit_scoring_routes_correctly():
    income = snap(ticker="O", dividend_yield=0.055, pay_frequency="monthly", beta=0.8,
                  sector="Real Estate")
    growth = snap(ticker="NVDA", dividend_yield=0.0003, revenue_growth=0.6, beta=1.9,
                  return_on_equity=0.9)
    dgro = snap(ticker="MSFT", dividend_yield=0.012, dividend_growth_5y=0.10,
                revenue_growth=0.12, beta=1.0)
    opt = snap(ticker="AAPL270115C00250000", quote_type="OPTION")
    assert rules.best_portfolio(income).key == "income"
    assert rules.best_portfolio(growth).key in ("growth", "aggressive")
    assert rules.best_portfolio(dgro).key in ("growth_income", "growth")
    assert rules.best_portfolio(opt).key == "aggressive"


def test_sizing_respects_cash_and_weight(led):
    s = snap(ticker="KO", price=60.0)
    assert rules.size_position(led, "growth_income", s) == pytest.approx(3000)
    opt = snap(ticker="AAPL270115C00250000", quote_type="OPTION", price=5.0)
    assert rules.size_position(led, "aggressive", opt) == pytest.approx(2000)
