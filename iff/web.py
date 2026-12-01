# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/web.py
# Created:  2026-12-01 05:55 UTC
# Updated:  2026-12-01 07:10 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Flask blueprint: type a ticker/name → background episode job, live
#           progress, scoreboard, holdings, one-click auto-update, downloads.
# ──────────────────────────────────────────────────────────────────────────────
from __future__ import annotations

import threading
import time
import traceback
import uuid
from functools import wraps
from pathlib import Path

from flask import Blueprint, abort, jsonify, render_template, request, send_file
from flask_login import current_user, login_required

from iff import config

iff_bp = Blueprint("iff", __name__)
_JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()   # one render at a time (CPU + ledger safety)


def admin_only(fn):
    @wraps(fn)
    @login_required
    def wrapper(*a, **kw):
        if not getattr(current_user, "is_admin", False):
            abort(403)
        return fn(*a, **kw)
    return wrapper


def actor_from_user():
    from iff.hub import Actor
    return Actor(name=getattr(current_user, "name", "") or getattr(current_user, "email", ""),
                 email=(getattr(current_user, "email", "") or "").lower(),
                 is_admin=bool(getattr(current_user, "is_admin", False)))


def staff_only(fn):
    """Admins and assigned portfolio managers."""
    @wraps(fn)
    @login_required
    def wrapper(*a, **kw):
        from iff.hub import Hub
        actor = actor_from_user()
        if not (actor.is_admin or Hub(_ledger()).can_access(actor)):
            abort(403)
        return fn(*a, **kw)
    return wrapper


def _ledger():
    from iff.ledger import Ledger
    return Ledger()


@iff_bp.route("/iff")
@admin_only
def page():
    return render_template("iff.html", active_page="iff", portfolios=config.PORTFOLIOS,
                           channel=config.CHANNEL_NAME, presenter=config.PRESENTER)


@iff_bp.route("/api/iff/scoreboard")
@admin_only
def scoreboard():
    led = _ledger()
    board = led.scoreboard()
    return jsonify({"scoreboard": board,
                    "holdings": {k: led.holdings(k) for k in config.PORTFOLIOS}})


@iff_bp.route("/api/iff/mark", methods=["POST"])
@admin_only
def mark():
    try:
        rep = _ledger().mark()
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 500
    return jsonify(rep)


def _run_job(job_id: str, params: dict, on_done=None) -> None:
    from iff import pipeline
    job = _JOBS[job_id]
    pipeline.set_log_sink(lambda m: job["log"].append(f"{time.strftime('%H:%M:%S')}  {m}"))
    with _LOCK:
        job["status"] = "running"
        try:
            job["manifest"] = pipeline.run_pick(**params)
            job["status"] = "done"
            if on_done:
                on_done(job["manifest"])
        except Exception as e:  # noqa: BLE001
            job["status"] = "error"
            job["error"] = str(e)
            job["log"].append(traceback.format_exc(limit=3))
        finally:
            pipeline.set_log_sink(None)


@iff_bp.route("/api/iff/pick", methods=["POST"])
@admin_only
def pick():
    data = request.get_json(force=True) or {}
    q = (data.get("query") or "").strip()
    if not q:
        return jsonify({"error": "Enter a ticker or name"}), 400
    pk = data.get("portfolio") or None
    if pk and pk not in config.PORTFOLIOS:
        return jsonify({"error": "Unknown portfolio"}), 400
    params = {
        "query": q, "portfolio": pk,
        "amount": float(data["amount"]) if data.get("amount") else None,
        "direction": -1 if data.get("short_fx") else 1,
        "tag": "special_situation" if data.get("special") else "core",
        "thesis": data.get("thesis", ""), "trade": not data.get("no_trade"),
        "publish": bool(data.get("publish")), "privacy": data.get("privacy", "private"),
        "force_template": bool(data.get("template")),
    }
    return jsonify({"job_id": start_job(q, params)})


def start_job(query: str, params: dict, on_done=None) -> str:
    job_id = uuid.uuid4().hex[:10]
    _JOBS[job_id] = {"id": job_id, "query": query, "status": "queued", "log": [],
                     "manifest": None, "error": None, "created": time.time()}
    threading.Thread(target=_run_job, args=(job_id, params, on_done), daemon=True).start()
    return job_id


@iff_bp.route("/api/iff/jobs/<job_id>")
@staff_only
def job_status(job_id):
    job = _JOBS.get(job_id)
    if not job:
        abort(404)
    return jsonify(job)


@iff_bp.route("/iff/file")
@staff_only
def file():
    p = Path(request.args.get("path", "")).resolve()
    root = config.OUTPUT_DIR.resolve()
    if root not in p.parents or not p.is_file():
        abort(404)
    return send_file(p, as_attachment=request.args.get("dl") == "1")
