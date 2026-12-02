# ──────────────────────────────────────────────────────────────────────────────
# File:     tests/test_iff_autopilot.py
# Created:  2026-12-01 11:45 UTC
# Updated:  2026-12-01 11:45 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Offline tests for the daily autopilot and YouTube publishing guard.
# ──────────────────────────────────────────────────────────────────────────────
from datetime import UTC, date, datetime, timedelta

import pytest

from iff import config, schedule, youtube
from iff.hub import Actor, Hub
from iff.ledger import Ledger
from iff.market_data import Snapshot


class FakeFeed:
    def last_prices(self, s): return {}
    def dividends(self, s): return {}
    def total_return_ratio(self, s, a, b): return 1.0
    def cash_yield(self): return 0.0


@pytest.fixture
def ap(tmp_path, monkeypatch):
    led = Ledger(tmp_path / "a.db", feed=FakeFeed())
    led.init_portfolios()
    a = schedule.Autopilot(led)
    calls = {"pick": [], "publish": [], "weekly": []}

    def fake_run_pick(query, **kw):
        calls["pick"].append((query, kw))
        job = tmp_path / f"job_{len(calls['pick'])}"
        job.mkdir()
        return {"job_dir": str(job), "title": f"{query} episode", "compliance": "PASS",
                "compliance_ok": kw.get("_ok", True), "duration_seconds": 540,
                "files": {}, "shorts": []}

    def fake_weekly(**kw):
        calls["weekly"].append(kw)
        return {"title": "Weekly", "job_dir": str(tmp_path)}

    monkeypatch.setattr("iff.pipeline.run_pick", fake_run_pick)
    monkeypatch.setattr("iff.pipeline.run_weekly", fake_weekly)
    monkeypatch.setattr(youtube, "publish_manifest",
                        lambda m, **kw: calls["publish"].append((m, kw)) or {"ok": True})
    monkeypatch.setattr(youtube, "publish_weekly", lambda m, **kw: {"ok": True})
    a.calls = calls
    return a


MON = date(2026, 12, 7)     # a Monday


def test_settings_validation_and_persistence(ap):
    s = ap.update_settings(enabled=True, run_time="17:15", short_times=["09:00", "13:00"],
                           days=[0, 1, 2, 3, 4], privacy="unlisted")
    assert s["enabled"] and s["run_time"] == "17:15" and s["days"] == [0, 1, 2, 3, 4]
    assert schedule.Autopilot(ap.ledger).settings()["privacy"] == "unlisted"
    for bad in ({"run_time": "25:00"}, {"privacy": "secret"}, {"nope": 1}):
        with pytest.raises(ValueError):
            ap.update_settings(**bad)


def test_plan_times(ap):
    ap.update_settings(run_time="16:45", episode_time="18:00",
                       short_times=["08:00", "12:00", "17:00"], weekly_day=5)
    p = ap.plan(MON)
    assert p["episode_at"].date() == MON and p["episode_at"].hour == 18
    shorts = p["short_times"]
    assert [t.date() for t in shorts] == [MON + timedelta(days=1)] * 2 + [MON]   # 17:00 same day
    assert p["weekly_at"] is None
    sat = ap.plan(MON + timedelta(days=5))
    assert sat["weekly_at"] is not None
    assert p["episode_at"].tzinfo is not None


def test_queue_order_and_moves(ap):
    a = ap.enqueue("O", "paycheck")
    b = ap.enqueue("NVDA", "builder")
    c = ap.enqueue("gold", "maverick")
    assert [q["query"] for q in ap.queue()] == ["O", "NVDA", "gold"]
    ap.move(c, -1)
    assert [q["query"] for q in ap.queue()] == ["O", "gold", "NVDA"]
    ap.dequeue(a)
    assert ap.queue()[0]["portfolio"] == "aggressive"
    assert b


def test_daily_runs_once_and_prefers_manager_decisions(ap):
    hub = Hub(ap.ledger)
    snap = Snapshot(ticker="XYZ", name="XYZ", quote_type="EQUITY", as_of="x", price=50.0)
    hub.buy(Actor("PM", "pm@x.com", True), "growth", "XYZ",
            "Strong moat and accelerating revenue growth.", snap=snap, reasons=["Market leader", "Revenue growth", "Buying opportunity"])
    ap.enqueue("O", "paycheck")
    ap.update_settings(auto_publish=True)
    r = ap.run_daily(MON)
    assert r["status"] == "done" and r["pick"]["source"] == "decision"
    q, kw = ap.calls["pick"][0]
    assert q == "XYZ" and kw["trade"] is False and kw["decision"]["symbol"] == "XYZ"
    assert len(ap.calls["publish"]) == 1
    pub_kw = ap.calls["publish"][0][1]
    assert pub_kw["privacy"] == "public" and len(pub_kw["short_times"]) == 3
    assert hub.decisions(symbol="XYZ")[0]["episode_dir"]           # linked to the episode
    # second call the same day does nothing (no double posting)
    assert ap.run_daily(MON)["status"] == "already-ran"
    assert len(ap.calls["pick"]) == 1
    # next day: no pending decisions → queue
    r2 = ap.run_daily(MON + timedelta(days=1))
    assert r2["pick"]["source"] == "queue" and ap.calls["pick"][1][0] == "O"
    assert ap.queue() == []
    # empty → skipped, still logged
    r3 = ap.run_daily(MON + timedelta(days=2))
    assert r3["status"] == "skipped" and r3["pick"]["source"] is None
    assert [x["status"] for x in ap.runs()] == ["skipped", "done", "done"]


def test_render_only_when_auto_publish_off(ap):
    ap.enqueue("O")
    r = ap.run_daily(MON)
    assert r["status"] == "done" and not ap.calls["publish"] and r["publish"] is False


def test_compliance_failure_blocks_upload(ap, monkeypatch):
    import iff.pipeline as pl
    orig = pl.run_pick
    monkeypatch.setattr(pl, "run_pick", lambda q, **kw: {**orig(q, **kw), "compliance_ok": False})
    ap.enqueue("O")
    ap.update_settings(auto_publish=True)
    r = ap.run_daily(MON)
    assert "skipped" in r["upload"] and not ap.calls["publish"]


def test_failure_logged_and_stale_run_not_retried(ap, monkeypatch):
    import iff.pipeline as pl

    def boom(q, **kw):
        raise RuntimeError("render exploded")
    monkeypatch.setattr(pl, "run_pick", boom)
    ap.enqueue("O")
    r = ap.run_daily(MON)
    assert r["status"] == "failed" and "render exploded" in r["error"]
    # simulate a crashed 'running' row from 4h ago
    day = MON + timedelta(days=1)
    with ap.ledger._conn() as c:
        c.execute("INSERT INTO daily_runs VALUES (?,?,?,?,?)",
                  (day.isoformat(), "running",
                   (datetime.now(UTC) - timedelta(hours=4)).isoformat(), None, None))
    assert ap.run_daily(day)["status"] == "already-ran"
    assert ap.run_row(day)["status"] == "failed"


def test_due_logic(ap, monkeypatch):
    assert schedule._due(ap) is None                       # disabled by default
    ap.update_settings(enabled=True, run_time="00:00", days=list(range(7)))
    assert schedule._due(ap) == datetime.now(schedule.TZ).date()
    ap.run_daily()
    assert schedule._due(ap) is None                       # already ran today


# ── YouTube guard ────────────────────────────────────────────────────────────
def test_find_account_uses_the_sites_own_channel_store(tmp_path, monkeypatch):
    from iff.accounts import Accounts
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "yt.db")
    assert youtube.find_account() is None and not youtube.status()["connected"]
    Accounts().save_channel(channel_id="UC1", handle="@InvestingForTheFuture2050",
                            title="Investing For Your Future", subscribers=12,
                            access_token="a", refresh_token="r2", connected_by="me@x.com")
    assert youtube.find_account()["refresh_token"] == "r2"
    assert youtube.status()["connected"]
    Accounts().save_channel(channel_id="UC2", handle="@other", title="Other", subscribers=0,
                            access_token="a", refresh_token="r3", connected_by="me@x.com")
    st = youtube.status()
    assert not st["connected"] and "not @investingforthefuture2050" in st["message"]


def test_verify_channel_refuses_wrong_channel():
    class YT:
        def __init__(self, handle): self.h = handle
        def channels(self): return self
        def list(self, **kw): return self
        def execute(self):
            return {"items": [{"id": "UC1", "snippet": {"customUrl": self.h, "title": "T"},
                               "statistics": {}}]}
    assert youtube.verify_channel(YT("@investingforthefuture2050"))["id"] == "UC1"
    with pytest.raises(youtube.YouTubeError):
        youtube.verify_channel(YT("@otherchannel"))


def test_channel_handle_default():
    assert config.YOUTUBE_CHANNEL_HANDLE == "@investingforthefuture2050"
