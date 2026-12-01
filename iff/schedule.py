# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/schedule.py
# Created:  2026-12-01 11:15 UTC
# Updated:  2026-12-01 11:15 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Daily autopilot: posting settings, pick queue, run log, the daily
#           job (update → pick → render → scheduled upload), and the in-app
#           scheduler thread that triggers it once per day.
# ──────────────────────────────────────────────────────────────────────────────
"""Daily autopilot.

Every day at `run_time` (default 4:45 pm New York, after the close):
  1. auto-update all portfolios (prices, dividends, carry, benchmarks);
  2. choose today's pick, in this order:
       a) the oldest Investment Hub buy/add/short decision (last 7 days) that has
          no episode yet — the trade is already booked by the manager;
       b) otherwise the next line of the pick queue (books the trade);
       c) otherwise no episode today (logged);
  3. render the episode + Shorts;
  4. if auto-publish is on, upload to the channel: the episode goes live at
     `episode_time`, the Shorts at `short_times` (next morning by default);
  5. on `weekly_day`, also render and schedule the weekly scoreboard review;
  6. write a ledger backup and a run-log row (one per day — never double-posts).
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import subprocess
import sys
import threading
import time
import traceback
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from iff import config
from iff.ledger import Ledger

log = logging.getLogger("iff.schedule")

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pick_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position REAL NOT NULL,
    query TEXT NOT NULL,
    portfolio TEXT,
    thesis TEXT,
    added_by TEXT,
    added_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_runs (
    run_date TEXT PRIMARY KEY,
    status TEXT NOT NULL,            -- running | done | skipped | failed
    started_at TEXT NOT NULL,
    finished_at TEXT,
    detail TEXT
);
"""

TZ = ZoneInfo(config.SCHEDULE_TZ)
STALE_HOURS = 3


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


class Autopilot:
    def __init__(self, ledger: Ledger | None = None):
        self.ledger = ledger or Ledger()
        with self.ledger._conn() as c:
            c.executescript(SCHEMA)

    # ── Settings ─────────────────────────────────────────────────────────────
    def settings(self) -> dict:
        out = dict(config.SCHEDULE_DEFAULTS)
        with self.ledger._conn() as c:
            row = c.execute("SELECT value FROM settings WHERE key='schedule'").fetchone()
        if row:
            out.update(json.loads(row["value"]))
        return out

    def update_settings(self, **changes) -> dict:
        cur = self.settings()
        for k, v in changes.items():
            if k not in config.SCHEDULE_DEFAULTS:
                raise ValueError(f"Unknown setting {k!r}")
            if k in ("run_time", "episode_time", "weekly_time"):
                _parse_hhmm(v)
            if k == "short_times":
                v = [t for t in (v or []) if t]
                for t in v:
                    _parse_hhmm(t)
            if k == "privacy" and v not in ("public", "unlisted", "private"):
                raise ValueError("privacy must be public, unlisted or private")
            if k == "days":
                v = sorted({int(d) for d in v if 0 <= int(d) <= 6})
            if k == "weekly_day":
                v = None if v in (None, "", -1, "-1") else int(v)
            if k in ("enabled", "auto_publish", "upload_captions"):
                v = bool(v)
            cur[k] = v
        with self.ledger._conn() as c:
            c.execute("INSERT OR REPLACE INTO settings VALUES ('schedule', ?)", (json.dumps(cur),))
        return cur

    # ── Queue ────────────────────────────────────────────────────────────────
    def queue(self) -> list[dict]:
        with self.ledger._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM pick_queue ORDER BY position, id")]

    def enqueue(self, query: str, portfolio: str | None = None, thesis: str = "",
                added_by: str = "") -> int:
        q = (query or "").strip()
        if not q:
            raise ValueError("Enter a ticker or name")
        pk = config.portfolio_key(portfolio) if portfolio else None
        with self.ledger._conn() as c:
            pos = c.execute("SELECT COALESCE(MAX(position), 0) + 1 p FROM pick_queue").fetchone()["p"]
            cur = c.execute("INSERT INTO pick_queue(position,query,portfolio,thesis,added_by,"
                            "added_at) VALUES (?,?,?,?,?,?)",
                            (pos, q, pk, thesis, added_by, _iso(_now_utc())))
            return int(cur.lastrowid)

    def dequeue(self, item_id: int) -> None:
        with self.ledger._conn() as c:
            c.execute("DELETE FROM pick_queue WHERE id=?", (item_id,))

    def move(self, item_id: int, direction: int) -> None:
        items = self.queue()
        idx = next((i for i, x in enumerate(items) if x["id"] == item_id), None)
        if idx is None:
            raise ValueError("Not in queue")
        j = idx + (-1 if direction < 0 else 1)
        if not 0 <= j < len(items):
            return
        a, b = items[idx], items[j]
        with self.ledger._conn() as c:
            c.execute("UPDATE pick_queue SET position=? WHERE id=?", (b["position"], a["id"]))
            c.execute("UPDATE pick_queue SET position=? WHERE id=?", (a["position"], b["id"]))

    def import_queue_file(self, path: Path | None = None) -> int:
        """Move lines from the legacy text queue (data/iff/pick_queue.txt) into the DB."""
        from iff.pipeline import pop_queue
        n = 0
        while True:
            item = pop_queue(path)
            if not item:
                return n
            self.enqueue(item[0], item[1], added_by="queue file")
            n += 1

    def _pop(self) -> Optional[dict]:
        items = self.queue()
        if not items:
            return None
        self.dequeue(items[0]["id"])
        return items[0]

    # ── Run log ──────────────────────────────────────────────────────────────
    def runs(self, limit: int = 30) -> list[dict]:
        with self.ledger._conn() as c:
            rows = [dict(r) for r in c.execute(
                "SELECT * FROM daily_runs ORDER BY run_date DESC LIMIT ?", (limit,))]
        for r in rows:
            r["detail"] = json.loads(r["detail"]) if r.get("detail") else {}
        return rows

    def run_row(self, day: date) -> Optional[dict]:
        with self.ledger._conn() as c:
            r = c.execute("SELECT * FROM daily_runs WHERE run_date=?", (day.isoformat(),)).fetchone()
        return dict(r) if r else None

    def _claim(self, day: date, force: bool) -> bool:
        """Insert today's run row; False if a run already exists (unless force)."""
        with self.ledger._conn() as c:
            existing = c.execute("SELECT * FROM daily_runs WHERE run_date=?",
                                 (day.isoformat(),)).fetchone()
            if existing and not force:
                if existing["status"] == "running":
                    started = datetime.fromisoformat(existing["started_at"])
                    if _now_utc() - started < timedelta(hours=STALE_HOURS):
                        return False
                    # stale (crashed) run: mark it and do NOT auto-retry — avoids double posts
                    c.execute("UPDATE daily_runs SET status='failed', finished_at=?, detail=? "
                              "WHERE run_date=?", (_iso(_now_utc()),
                                                   json.dumps({"error": "stale run (crashed)"}),
                                                   day.isoformat()))
                return False
            c.execute("INSERT OR REPLACE INTO daily_runs VALUES (?,?,?,?,?)",
                      (day.isoformat(), "running", _iso(_now_utc()), None, None))
        return True

    def _finish(self, day: date, status: str, detail: dict) -> None:
        with self.ledger._conn() as c:
            c.execute("UPDATE daily_runs SET status=?, finished_at=?, detail=? WHERE run_date=?",
                      (status, _iso(_now_utc()), json.dumps(detail, default=str),
                       day.isoformat()))

    # ── Plan ─────────────────────────────────────────────────────────────────
    def plan(self, day: date | None = None) -> dict:
        """When today's content is produced and goes live (New York time)."""
        s = self.settings()
        day = day or datetime.now(TZ).date()
        run_at = _at(day, s["run_time"])
        ep_at = _at(day, s["episode_time"])
        if ep_at <= run_at:
            ep_at += timedelta(days=1)
        shorts = []
        for t in s["short_times"]:
            at = _at(day, t)
            if at <= run_at:
                at += timedelta(days=1)
            shorts.append(at)
        weekly = None
        if s.get("weekly_day") is not None and day.weekday() == s["weekly_day"]:
            weekly = _at(day, s["weekly_time"])
            if weekly <= run_at:
                weekly += timedelta(days=1)
        return {"day": day.isoformat(), "runs_today": day.weekday() in s["days"],
                "run_at": run_at, "episode_at": ep_at, "short_times": shorts,
                "weekly_at": weekly}

    def next_pick_preview(self) -> dict:
        dec = self._pending_decision()
        if dec:
            return {"source": "decision", "symbol": dec["symbol"], "portfolio": dec["portfolio"],
                    "decision_id": dec["id"], "by": dec["author_name"]}
        q = self.queue()
        if q:
            return {"source": "queue", "symbol": q[0]["query"], "portfolio": q[0]["portfolio"]}
        return {"source": None}

    def _pending_decision(self) -> Optional[dict]:
        from iff.hub import Hub
        hub = Hub(self.ledger)
        cutoff = (_now_utc() - timedelta(days=7)).isoformat()
        cands = [d for d in hub.decisions(limit=200)
                 if d["action"] in ("buy", "add", "short") and d["status"] == "executed"
                 and not d.get("episode_dir") and d["created_at"] >= cutoff
                 and d.get("author_name") != "Studio (daily pick)"]
        return sorted(cands, key=lambda d: d["id"])[0] if cands else None

    # ── The daily job ────────────────────────────────────────────────────────
    def run_daily(self, day: date | None = None, force: bool = False,
                  publish: Optional[bool] = None) -> dict:
        from iff import pipeline
        s = self.settings()
        day = day or datetime.now(TZ).date()
        if not self._claim(day, force):
            return {"status": "already-ran", "day": day.isoformat()}
        publish = s["auto_publish"] if publish is None else publish
        plan = self.plan(day)
        detail: dict = {"plan": {k: (v.isoformat() if isinstance(v, datetime) else
                                     [x.isoformat() for x in v] if isinstance(v, list) else v)
                                 for k, v in plan.items()}, "publish": publish}
        try:
            detail["mark"] = {k: v for k, v in self.ledger.mark().items()
                              if k in ("priced", "dividends", "expired", "stop_outs",
                                       "missing_prices")}
            manifest = None
            dec = self._pending_decision()
            if dec:
                from iff.hub import Hub
                hub = Hub(self.ledger)
                detail["pick"] = {"source": "decision", "decision_id": dec["id"],
                                  "symbol": dec["symbol"], "portfolio": dec["portfolio"]}
                snap = None
                pos = self.ledger.find_open(dec["portfolio"], dec["symbol"])
                if pos and (pos.get("price_source") or "market") == "manual":
                    from iff.market_data import manual_snapshot
                    snap = manual_snapshot(pos["symbol"], pos["name"] or pos["symbol"],
                                           pos["last_price"] or pos["entry_price"],
                                           kind="bond" if pos["asset_type"] == "bond" else "stock",
                                           coupon=pos.get("coupon"), maturity=pos.get("maturity"))
                manifest = pipeline.run_pick(dec["symbol"], portfolio=dec["portfolio"],
                                             trade=False, decision=dec,
                                             manager=hub.managers()[dec["portfolio"]],
                                             snapshot=snap, ledger=self.ledger)
                hub.attach_episode(dec["id"], manifest["job_dir"])
            else:
                item = self._pop()
                if item:
                    detail["pick"] = {"source": "queue", "symbol": item["query"],
                                      "portfolio": item["portfolio"]}
                    manifest = pipeline.run_pick(item["query"], portfolio=item["portfolio"],
                                                 thesis=item.get("thesis") or "",
                                                 ledger=self.ledger)
                else:
                    detail["pick"] = {"source": None,
                                      "note": "No pending Hub decisions and the queue is empty"}
            if manifest:
                detail["episode"] = {"title": manifest.get("title"),
                                     "job_dir": manifest["job_dir"],
                                     "compliance": manifest.get("compliance"),
                                     "minutes": round((manifest.get("duration_seconds") or 0) / 60, 1)}
                if publish:
                    if not manifest.get("compliance_ok"):
                        detail["upload"] = {"skipped": "compliance check failed — review the "
                                                       "script, then upload from the Studio"}
                    else:
                        from iff import youtube
                        detail["upload"] = youtube.publish_manifest(
                            manifest, privacy=s["privacy"], episode_at=plan["episode_at"],
                            short_times=plan["short_times"], captions=s["upload_captions"])
            if plan["weekly_at"]:
                wk = pipeline.run_weekly(ledger=self.ledger)
                detail["weekly"] = {"title": wk["title"], "job_dir": wk["job_dir"]}
                if publish:
                    from iff import youtube
                    detail["weekly"]["upload"] = youtube.publish_weekly(
                        wk, privacy=s["privacy"], at=plan["weekly_at"])
            self.ledger.mark()
            detail["backup"] = str(self.ledger.export())
            status = "done" if manifest or plan["weekly_at"] else "skipped"
        except Exception as e:  # noqa: BLE001
            detail["error"] = str(e)
            detail["traceback"] = traceback.format_exc(limit=6)
            status = "failed"
            log.error("daily run failed: %s", e)
        self._finish(day, status, detail)
        return {"status": status, "day": day.isoformat(), **detail}


def _parse_hhmm(t: str) -> tuple[int, int]:
    try:
        h, m = (int(x) for x in str(t).split(":"))
        if not (0 <= h < 24 and 0 <= m < 60):
            raise ValueError
        return h, m
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"Time must be HH:MM, got {t!r}") from e


def _at(day: date, hhmm: str) -> datetime:
    h, m = _parse_hhmm(hhmm)
    return datetime(day.year, day.month, day.day, h, m, tzinfo=TZ)


# ── In-app scheduler thread ───────────────────────────────────────────────────
_started = False


def _due(ap: Autopilot) -> Optional[date]:
    s = ap.settings()
    if not s["enabled"]:
        return None
    now = datetime.now(TZ)
    day = now.date()
    if day.weekday() not in s["days"]:
        return None
    if now < _at(day, s["run_time"]):
        return None
    if ap.run_row(day):
        return None
    return day


def _loop(interval: int = 60) -> None:
    lock_path = config.DATA_DIR / "scheduler.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            ap = Autopilot()
            day = _due(ap)
            if day:
                with open(lock_path, "w") as fh:
                    try:
                        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        day = None                       # another process is running it
                    if day:
                        log.info("autopilot: starting daily run for %s", day)
                        # separate process: isolates memory/CPU of video rendering
                        subprocess.run([sys.executable, "-m", "iff", "daily", "--scheduled"],
                                       cwd=str(config.ROOT_DIR), env=os.environ.copy(),
                                       timeout=3 * 3600, check=False)
        except Exception as e:  # noqa: BLE001
            log.error("autopilot loop error: %s", e)
        time.sleep(interval)


def start_background_scheduler() -> bool:
    """Start the once-a-minute checker (idempotent). Enabled with IFF_SCHEDULER=1."""
    global _started
    if _started or os.getenv("IFF_SCHEDULER", "0") != "1":
        return False
    _started = True
    threading.Thread(target=_loop, name="iff-autopilot", daemon=True).start()
    log.info("IFF autopilot scheduler started")
    return True
