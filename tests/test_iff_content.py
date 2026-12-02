# ──────────────────────────────────────────────────────────────────────────────
# File:     tests/test_iff_content.py
# Created:  2026-12-01 06:10 UTC
# Updated:  2026-12-01 06:10 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Offline tests: instrument parsing, fact sheet, compliance guard,
#           template script, captions, slides, queue, web blueprint.
# ──────────────────────────────────────────────────────────────────────────────
import json
from pathlib import Path

import pytest

from iff import compliance, config
from iff.facts import build_fact_sheet, pct
from iff.market_data import MarketDataError, Snapshot, occ_symbol, parse_instrument
from iff.scriptwriter import (
    VideoScript,
    full_narration,
    short_name,
    split_sentences,
    write_template,
)
from iff.video import _srt_time, fallback_cues, write_srt


def _snap(**kw):
    base = {"ticker": "O", "name": "Realty Income Corporation", "quote_type": "EQUITY",
            "as_of": "2026-11-30T21:00:00+00:00", "price": 59.62, "sector": "Real Estate",
            "dividend_yield": 0.0546, "annual_dividend": 3.255, "pay_frequency": "monthly",
            "beta": 0.65, "return_1y": 0.10, "max_drawdown_5y": -0.38, "trailing_pe": 40.8,
            "summary": ("Realty Income is a real estate investment trust. It operates in all "
                        "50 U.S. states and the U.K. It has paid dividends monthly for decades.")}
    base.update(kw)
    return Snapshot(**base)


BOARD = [{"key": k, "name": s.name, "short": s.short, "color": s.color, "nav": 100_000.0,
          "return": 0.0, "benchmark_return": 0.0, "benchmark_label": "x", "positions": 1,
          "min_positions": 26, "max_positions": 50, "income": 0.0, "cash_pct": 0.97,
          "spy_return": 0.0, "agg_return": 0.0}
         for k, s in config.PORTFOLIOS.items()]
TRADE = {"amount": 3000.0, "quantity": 50.3187, "price": 59.62, "weight": 0.03,
         "added_to_existing": False, "direction": 1}


# ── instruments ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize("q,kind,sym", [
    ("AAPL 2027-01-15 C 250", "option", "AAPL270115C00250000"),
    ("aapl 2027-01-15 put 187.5", "option", "AAPL270115P00187500"),
    ("AAPL270115C00250000", "option", "AAPL270115C00250000"),
    ("EUR/USD", "forex", "EURUSD=X"),
    ("USDJPY=X", "forex", "USDJPY=X"),
    ("MSFT", "security", "MSFT"),
    ("Realty Income", "security", "Realty Income"),
])
def test_parse_instrument(q, kind, sym):
    r = parse_instrument(q)
    assert r["asset_type"] == kind and r["symbol"] == sym


def test_forex_crosses_allowed_and_unknown_rejected():
    assert parse_instrument("AUD/JPY")["symbol"] == "AUDJPY=X"
    assert parse_instrument("audjpy")["asset_type"] == "forex"
    with pytest.raises(MarketDataError):
        parse_instrument("XYZ/USD")


def test_occ_symbol():
    assert occ_symbol("spy", "2027-03-19", "put", 512.5) == "SPY270319P00512500"


# ── fact sheet & compliance ──────────────────────────────────────────────────
def test_fact_sheet_contains_trade_and_scoreboard():
    fs = build_fact_sheet(_snap(), "income", TRADE, BOARD, ["yield 5.5% ≥ 3.0%"], 1)
    txt = fs.as_text()
    assert "$59.62" in txt and "5.46%" in txt and "$3,000.00" in txt
    assert "Scoreboard — The Maverick Portfolio value" in txt
    assert "Pick number since launch: #1" in txt


def test_compliance_flags_invented_numbers_and_hype():
    fs = build_fact_sheet(_snap(), "income", TRADE, BOARD)
    good = "The yield is 5.46%, call it 5.5%, and we bought at $59.62. This is education."
    assert compliance.check_text(good, fs.values(), require_disclaimer=True).ok
    bad = "Revenue will hit $9.9 billion and it is guaranteed to double. Education only."
    rep = compliance.check_text(bad, fs.values(), require_disclaimer=True)
    assert not rep.ok
    assert any("9.9" in n for n in rep.unknown_numbers)
    assert "guaranteed" in rep.banned_phrases


def test_compliance_ignores_index_name_and_years():
    fs = build_fact_sheet(_snap(), "income", TRADE, BOARD)
    txt = "Founded in 1969, it beat the S&P 500 last year. Educational content."
    assert compliance.check_text(txt, fs.values(), require_disclaimer=True).ok


def test_missing_disclaimer_detected():
    rep = compliance.check_text("We bought at $59.62.", ["$59.62"], require_disclaimer=True)
    assert rep.missing_disclaimer


def test_pct_no_negative_zero():
    assert pct(-0.0000001, 2, True) == "+0.00%"


# ── script writer (template) ─────────────────────────────────────────────────
def test_template_script_is_compliant_and_ordered():
    snap = _snap()
    fs = build_fact_sheet(snap, "income", TRADE, BOARD, ["pays monthly"], 1)
    script = write_template(fs, snap.summary, "Tuesday, December 01, 2026", TRADE, BOARD)
    assert [s.key for s in script.segments] == [k for k, _ in config.SEGMENTS]
    text = full_narration(script)
    assert config.PRESENTER["signature_open"] in text
    assert config.DISCLAIMER_SPOKEN in text
    extra = [config.DISCLAIMER_SPOKEN, config.PRESENTER["signature_close"]]
    rep = compliance.check_text(text, fs.values(), extra, require_disclaimer=True)
    assert rep.ok, rep.summary()
    VideoScript.model_validate_json(script.model_dump_json())   # round-trips


def test_split_sentences_keeps_abbreviations():
    s = split_sentences("It operates in all 50 U.S. states. It is listed in the U.K. Great.")
    assert s[0] == "It operates in all 50 U.S. states."


def test_short_name():
    assert short_name("Realty Income Corporation") == "REALTY INCOME"


# ── captions ──────────────────────────────────────────────────────────────────
def test_srt(tmp_path):
    cues = fallback_cues("One two three. Four five six seven eight nine.", 9.0)
    assert cues[0][1] == pytest.approx(3.0)
    p = write_srt(cues, tmp_path / "x.srt")
    body = p.read_text()
    assert "00:00:00,000 --> 00:00:03,000" in body
    assert _srt_time(3723.5) == "01:02:03,500"


# ── slides ────────────────────────────────────────────────────────────────────
def test_slides_render(tmp_path):
    from PIL import Image

    from iff import slides
    a = slides.long_slide(tmp_path / "a.png", heading="The Numbers", ticker="O",
                          name="Realty Income", price="$59.62", portfolio_short="INCOME",
                          portfolio_color="#2BB3A3", bullets=["Yield: 5.5%"], hero_text="Hi")
    b = slides.short_slide(tmp_path / "b.png", caption="Hello world", ticker="O",
                           portfolio_short="INCOME", portfolio_color="#2BB3A3")
    c = slides.thumbnail(tmp_path / "c.jpg", headline="Monthly", subtext="5.5% yield",
                         ticker="O", portfolio_short="INCOME", portfolio_color="#2BB3A3",
                         change_text="+10% 1Y")
    assert Image.open(a).size == (1920, 1080)
    assert Image.open(b).size == (1080, 1920)
    assert Image.open(c).size == (1280, 720)


# ── queue ─────────────────────────────────────────────────────────────────────
def test_queue_pops_in_order(tmp_path):
    from iff.pipeline import PipelineError, pop_queue
    q = tmp_path / "q.txt"
    q.write_text("# comment\nO | income\n\nMSFT\nBAD | nope\n")
    assert pop_queue(q) == ("O", "income")
    assert pop_queue(q) == ("MSFT", None)
    with pytest.raises(PipelineError):
        pop_queue(q)
    assert pop_queue(q) is None
    assert "O | income" in (tmp_path / "q_done.txt").read_text()


# ── web blueprint ─────────────────────────────────────────────────────────────
def test_web_blueprint_routes(tmp_path, monkeypatch):
    from flask import Flask
    from flask_login import LoginManager, UserMixin, login_user

    from iff import web
    from iff.ledger import Ledger

    class FakeFeed:
        def last_prices(self, s): return {}
        def dividends(self, s): return {}
        def total_return_ratio(self, s, a, b): return 1.0
        def cash_yield(self): return 0.0

    monkeypatch.setattr(web, "_ledger", lambda: Ledger(tmp_path / "w.db", feed=FakeFeed()))

    class U(UserMixin):
        id = "1"
        is_admin = True

    app = Flask(__name__)
    app.secret_key = "t"
    lm = LoginManager(app)
    lm.user_loader(lambda _id: U())
    app.register_blueprint(web.iff_bp)

    @app.route("/_login")
    def _login():
        login_user(U())
        return "ok"

    c = app.test_client()
    assert c.get("/api/iff/scoreboard").status_code in (302, 401)   # login required
    c.get("/_login")
    r = c.get("/api/iff/scoreboard")
    assert r.status_code == 200
    assert len(json.loads(r.data)["scoreboard"]) == len(config.PORTFOLIOS)
    assert c.post("/api/iff/pick", json={"query": ""}).status_code == 400
    assert c.post("/api/iff/pick", json={"query": "O", "portfolio": "x"}).status_code == 400
    assert c.post("/api/iff/mark").status_code == 200
    assert c.get("/iff/file?path=/etc/passwd").status_code == 404


def test_template_parses():
    from jinja2 import Environment
    src = (Path(__file__).resolve().parent.parent / "iff" / "templates" / "iff.html").read_text()
    Environment().parse(src)


def test_portfolio_names_and_aliases():
    assert [s.short for s in config.PORTFOLIOS.values()] == \
        ["PAYCHECK", "COMPOUNDER", "BUILDER", "MAVERICK"]
    for alias, key in (("maverick", "aggressive"), ("The Paycheck Portfolio", "income"),
                       ("Compounder", "growth_income"), ("builder", "growth"),
                       ("aggressive", "aggressive")):
        assert config.portfolio_key(alias) == key
    with pytest.raises(KeyError):
        config.portfolio_key("nope")
