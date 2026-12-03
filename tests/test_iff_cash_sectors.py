# ─────────────────────────────────────────────────────────────────────────────
# File:     tests/test_iff_cash_sectors.py
# Created:  2026-12-03 05:55 UTC
# Purpose:  Investment Hub: free cash vs short-sale collateral (Reg T 150%),
#           cash interest on free cash only, sector breakdown that sums to NAV.
# ─────────────────────────────────────────────────────────────────────────────
from datetime import timedelta

import pytest

from iff import config
from iff.ledger import Ledger, LedgerError
from tests.test_iff_instruments import FakeFeed

INCEPTION = config.INCEPTION_DATE


@pytest.fixture
def led(tmp_path):
    lg = Ledger(tmp_path / "c.db", feed=FakeFeed())
    lg.init_portfolios()
    return lg


def _short(led, amount=3000, price=50.0):
    return led.buy("aggressive", symbol="XYZ", name="XYZ", asset_type="stock", price=price,
                   amount=amount, direction=-1, borrow_rate=0.02, trade_date=INCEPTION,
                   sector="Technology")


def test_short_proceeds_and_margin_are_locked(led):
    _short(led, 3000)
    cb = led.cash_breakdown("aggressive")
    assert cb["total"] == pytest.approx(103_000)              # proceeds on the books
    assert cb["short_proceeds_held"] == pytest.approx(3000)
    assert cb["short_margin_held"] == pytest.approx(1500)     # 50% Reg T margin
    assert cb["collateral_total"] == pytest.approx(4500)      # 150% of the short
    assert cb["free"] == pytest.approx(98_500)                # 100k own cash − 1.5k margin
    assert cb["free_pct"] == pytest.approx(0.985)
    assert led.nav("aggressive") == pytest.approx(100_000)


def test_collateral_marks_to_market(led):
    _short(led, 3000)                                          # 60 sh @ 50
    led.feed.prices["XYZ"] = 60.0                              # stock rallies → loss
    led.mark(as_of=INCEPTION + timedelta(days=1))
    cb = led.cash_breakdown("aggressive")
    assert cb["short_market_value"] == pytest.approx(3600)
    assert cb["collateral_total"] == pytest.approx(5400)
    assert cb["free"] == pytest.approx(cb["total"] - 5400)


def test_short_proceeds_cannot_fund_longs(led):
    # Spend nearly all free cash on longs (rules off to isolate the cash check)
    _short(led, 3000)
    free = led.cash_breakdown("aggressive")["free"]
    led.buy("aggressive", symbol="AAA", name="AAA", asset_type="stock", price=10.0,
            amount=free - 100, enforce_rules=False, trade_date=INCEPTION)
    with pytest.raises(LedgerError, match="free cash"):
        led.buy("aggressive", symbol="BBB", name="BBB", asset_type="stock", price=10.0,
                amount=2000, enforce_rules=False, trade_date=INCEPTION)   # only proceeds left


def test_short_needs_margin_from_free_cash(led):
    led.buy("aggressive", symbol="AAA", name="AAA", asset_type="stock", price=10.0,
            amount=99_500, enforce_rules=False, trade_date=INCEPTION)    # $500 free left
    with pytest.raises(LedgerError, match="short margin"):
        _short(led, 2000)                                      # needs $1,000 margin


def test_interest_only_on_free_cash(led):
    led.feed.cy = 0.05
    _short(led, 3000)
    rep = led.mark(as_of=INCEPTION + timedelta(days=365))
    # free cash 98,500 earns 5%; the 4,500 of collateral earns the 0% retail rebate
    assert rep["interest"]["aggressive"] == pytest.approx(98_500 * 0.05, abs=5.0)
    assert rep["interest"]["income"] == pytest.approx(100_000 * 0.05, abs=5.0)


def test_sector_breakdown_sums_to_nav(led):
    led.buy("aggressive", symbol="MSFT", name="Microsoft", asset_type="stock", price=400.0,
            amount=3000, sector="Technology", trade_date=INCEPTION)
    led.buy("aggressive", symbol="JNJ", name="J&J", asset_type="stock", price=150.0,
            amount=2000, sector="Healthcare", trade_date=INCEPTION)
    _short(led, 2000)                                          # short in Technology
    rows = led.sector_breakdown("aggressive")
    by = {r["sector"]: r for r in rows}
    assert by["Technology"]["long"] == pytest.approx(3000, abs=1)
    assert by["Technology"]["short"] == pytest.approx(-2000, abs=1)
    assert by["Technology"]["net"] == pytest.approx(1000, abs=1)
    assert by["Healthcare"]["weight"] == pytest.approx(0.02, abs=0.001)
    assert by["Short-sale collateral (locked)"]["net"] == pytest.approx(3000, abs=1)
    assert by["Cash (free)"]["kind"] == "cash"
    assert sum(r["net"] for r in rows) == pytest.approx(led.nav("aggressive"), abs=1)
    assert sum(r["weight"] for r in rows) == pytest.approx(1.0, abs=0.001)


def test_scoreboard_cash_is_free_cash(led):
    _short(led, 3000)
    b = next(x for x in led.scoreboard() if x["key"] == "aggressive")
    assert b["cash"] == pytest.approx(98_500) and b["cash_total"] == pytest.approx(103_000)
    assert b["cash_pct"] == pytest.approx(0.985)
