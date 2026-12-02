# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/hub_web.py
# Created:  2026-12-01 07:15 UTC
# Updated:  2026-12-02 02:20 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Investment Hub web API + page (/hub): portfolios, managers, ticker
#           lookup & research, trade tickets (preview → buy/sell), decision
#           log, watchlists, decision → episode.
# ──────────────────────────────────────────────────────────────────────────────
from __future__ import annotations

import csv
import io
import logging
import os
from pathlib import Path

from flask import Blueprint, Response, jsonify, render_template, request

from iff import config, research
from iff.hub import Hub, HubError, PermissionDenied
from iff.ledger import LedgerError
from iff.market_data import MarketDataError
from iff.rules import RuleViolation
from iff.web import _ledger, actor_from_user, staff_only, start_job

log = logging.getLogger("iff.hub_web")
hub_bp = Blueprint("hub", __name__)


def _hub() -> Hub:
    return Hub(_ledger())


def _err(e: Exception):
    code = 403 if isinstance(e, PermissionDenied) else 400
    return jsonify({"error": str(e)}), code


EXPECTED = (HubError, LedgerError, RuleViolation, MarketDataError, ValueError)


@hub_bp.app_context_processor
def _hub_nav():
    """Expose `is_hub_member` to templates (sidebar link for admins + managers)."""
    from flask_login import current_user
    try:
        if not getattr(current_user, "is_authenticated", False):
            return {"is_hub_member": False}
        actor = actor_from_user()
        return {"is_hub_member": actor.is_admin or _hub().can_access(actor)}
    except Exception:  # noqa: BLE001
        return {"is_hub_member": False}


@hub_bp.route("/hub")
@staff_only
def page():
    return render_template("iff_hub.html", active_page="hub", channel=config.CHANNEL_NAME,
                           portfolios=config.PORTFOLIOS)


@hub_bp.route("/api/hub/overview")
@staff_only
def overview():
    actor = actor_from_user()
    data = _hub().overview(actor)
    if actor.is_admin:
        try:
            from iff.accounts import Accounts
            users = Accounts(_ledger()).list()
            emails = {u["email"] for u in users}
            for p in data["portfolios"]:
                p["manager"]["has_login"] = bool(p["manager"].get("email")) and \
                    p["manager"]["email"] in emails
            data["users"] = users
        except Exception as e:  # noqa: BLE001 — accounts only exist on the standalone site
            log.info("accounts unavailable: %s", e)
    return jsonify(data)


@hub_bp.route("/api/hub/refresh", methods=["POST"])
@staff_only
def refresh():
    try:
        rep = _hub().ledger.mark()
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"Update failed: {e}"}), 502
    return jsonify(rep)


# ── Lookup & research ─────────────────────────────────────────────────────────
@hub_bp.route("/api/hub/search")
@staff_only
def search():
    try:
        return jsonify(research.search(request.args.get("q", "")))
    except MarketDataError as e:
        return _err(e)


@hub_bp.route("/api/hub/research")
@staff_only
def research_view():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"error": "Enter a ticker or name"}), 400
    try:
        data = research.dossier(q, _ledger())
    except EXPECTED as e:
        return _err(e)
    hub = _hub()
    sym = data["snapshot"]["ticker"]
    data["decisions"] = hub.decisions(symbol=sym, limit=50)
    return jsonify(data)


@hub_bp.route("/api/hub/brief", methods=["POST"])
@staff_only
def brief():
    q = (request.get_json(force=True) or {}).get("query", "").strip()
    try:
        return jsonify(research.ai_brief(research.dossier(q, _ledger())))
    except EXPECTED as e:
        return _err(e)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 400


# ── Trading ───────────────────────────────────────────────────────────────────
def _payload():
    return request.get_json(force=True) or {}


def _trade_kwargs(d: dict) -> dict:
    manual = None
    if d.get("manual"):
        m = d["manual"]
        manual = {"symbol": m.get("symbol") or d.get("query", ""), "name": m.get("name", ""),
                  "price": m.get("price"), "kind": m.get("kind", "stock"),
                  "coupon": m.get("coupon"), "maturity": m.get("maturity"),
                  "sector": m.get("sector", "")}
    tag = "special_situation" if d.get("special") else "ipo" if d.get("ipo") else "core"
    return {"amount": d.get("amount"),
            "direction": -1 if (d.get("short") or d.get("short_fx")) else 1,
            "tag": tag, "leverage": float(d.get("leverage") or 1), "units": d.get("units"),
            "manual": manual}


@hub_bp.route("/api/hub/preview", methods=["POST"])
@staff_only
def preview():
    d = _payload()
    try:
        if d.get("side") == "sell":
            return jsonify({"ok": True, **_hub().sell(
                actor_from_user(), d["portfolio"], d["symbol"], thesis="",
                fraction=d.get("fraction"), quantity=d.get("quantity") or None,
                price=d.get("price") or None, dry_run=True)})
        return jsonify(_hub().preview_buy(actor_from_user(), d["portfolio"], d.get("query", ""),
                                          **_trade_kwargs(d)))
    except KeyError as e:
        return jsonify({"error": f"Missing field {e}"}), 400
    except EXPECTED as e:
        return _err(e)


@hub_bp.route("/api/hub/buy", methods=["POST"])
@staff_only
def buy():
    d = _payload()
    try:
        return jsonify(_hub().buy(
            actor_from_user(), d["portfolio"], d.get("query", ""), d.get("thesis", ""),
            conviction=d.get("conviction"), target_price=d.get("target_price"),
            stop_price=d.get("stop_price"), horizon=d.get("horizon", ""),
            reasons=d.get("reasons"), **_trade_kwargs(d)))
    except KeyError as e:
        return jsonify({"error": f"Missing field {e}"}), 400
    except EXPECTED as e:
        return _err(e)


@hub_bp.route("/api/hub/sell", methods=["POST"])
@staff_only
def sell():
    d = _payload()
    try:
        return jsonify(_hub().sell(actor_from_user(), d["portfolio"], d["symbol"],
                                   d.get("thesis", ""), fraction=d.get("fraction"),
                                   quantity=d.get("quantity") or None,
                                   price=d.get("price") or None,
                                   conviction=d.get("conviction"), reasons=d.get("reasons")))
    except KeyError as e:
        return jsonify({"error": f"Missing field {e}"}), 400
    except EXPECTED as e:
        return _err(e)


@hub_bp.route("/api/hub/position")
@staff_only
def position_report():
    try:
        rep = _hub().ledger.position_report(request.args["portfolio"], request.args["symbol"])
    except KeyError:
        return jsonify({"error": "portfolio and symbol required"}), 400
    except EXPECTED as e:
        return _err(e)
    return jsonify(rep)


@hub_bp.route("/api/hub/price", methods=["POST"])
@staff_only
def set_price():
    d = _payload()
    try:
        _hub().set_price(actor_from_user(), d["portfolio"], d["symbol"], d["price"])
        return jsonify({"ok": True})
    except KeyError as e:
        return jsonify({"error": f"Missing field {e}"}), 400
    except EXPECTED as e:
        return _err(e)


@hub_bp.route("/api/hub/fx-rates", methods=["GET", "POST"])
@staff_only
def fx_rates():
    led = _hub().ledger
    if request.method == "POST":
        if not actor_from_user().is_admin:
            return jsonify({"error": "Only an admin can change interest rates"}), 403
        d = _payload()
        try:
            led.set_fx_rate(d["currency"], float(d["rate"]), source=d.get("source", "manual"))
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "currency and rate (decimal) required"}), 400
        except LedgerError as e:
            return _err(e)
    return jsonify(led.fx_rates())


# ── Decisions & watchlist ─────────────────────────────────────────────────────
@hub_bp.route("/api/hub/decisions")
@staff_only
def decisions():
    return jsonify(_hub().decisions(portfolio=request.args.get("portfolio") or None,
                                    symbol=request.args.get("symbol") or None,
                                    limit=int(request.args.get("limit", 200))))


@hub_bp.route("/api/hub/decisions.csv")
@staff_only
def decisions_csv():
    rows = _hub().decisions(limit=100_000)
    buf = io.StringIO()
    cols = ["id", "created_at", "portfolio", "symbol", "name", "action", "status", "quantity",
            "price", "amount", "conviction", "reason_1", "reason_2", "reason_3",
            "target_price", "stop_price", "horizon", "author_name", "thesis"]
    for r in rows:
        for i, txt in enumerate((r.get("reasons") or [])[:3], 1):
            r[f"reason_{i}"] = txt
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    fname = config.stamped("decision_log", "csv")
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={fname}"})


@hub_bp.route("/api/hub/note", methods=["POST"])
@staff_only
def note():
    d = _payload()
    try:
        did = _hub().note(actor_from_user(), d["portfolio"], d["symbol"], d["action"],
                          d.get("thesis", ""), conviction=d.get("conviction"),
                          target_price=d.get("target_price"), stop_price=d.get("stop_price"),
                          horizon=d.get("horizon", ""), name=d.get("name", ""),
                          reasons=d.get("reasons"))
        return jsonify({"decision_id": did})
    except KeyError as e:
        return jsonify({"error": f"Missing field {e}"}), 400
    except EXPECTED as e:
        return _err(e)


@hub_bp.route("/api/hub/watchlist", methods=["POST", "DELETE"])
@staff_only
def watchlist():
    d = _payload()
    try:
        hub = _hub()
        if request.method == "DELETE":
            hub.remove_watch(actor_from_user(), d["portfolio"], d["symbol"])
        else:
            hub.add_watch(actor_from_user(), d["portfolio"], d["symbol"], d.get("note", ""),
                          d.get("target_entry"), d.get("name", ""))
        return jsonify({"ok": True})
    except KeyError as e:
        return jsonify({"error": f"Missing field {e}"}), 400
    except EXPECTED as e:
        return _err(e)


# ── Managers (admin) ──────────────────────────────────────────────────────────
@hub_bp.route("/api/hub/managers", methods=["POST"])
@staff_only
def set_manager():
    if not actor_from_user().is_admin:
        return jsonify({"error": "Only an admin can assign portfolio managers"}), 403
    d = _payload()
    try:
        return jsonify(_hub().set_manager(d["portfolio"], d.get("name", ""), d.get("email", ""),
                                          d.get("title", ""), d.get("bio", "")))
    except KeyError as e:
        return jsonify({"error": f"Missing field {e}"}), 400
    except HubError as e:
        return _err(e)


# ── Decision → episode ────────────────────────────────────────────────────────
@hub_bp.route("/api/hub/episode", methods=["POST"])
@staff_only
def episode():
    d = _payload()
    hub = _hub()
    actor = actor_from_user()
    try:
        dec = hub.decision(int(d["decision_id"]))
        hub.require(actor, dec["portfolio"])
    except (KeyError, ValueError):
        return jsonify({"error": "decision_id required"}), 400
    except HubError as e:
        return _err(e)
    if dec["action"] not in ("buy", "add", "short"):
        return jsonify({"error": "Episodes are produced for buy, add and short decisions"}), 400
    mgr = hub.managers()[dec["portfolio"]]
    pos = hub.ledger.find_open(dec["portfolio"], dec["symbol"])
    snap = None
    if pos and (pos.get("price_source") or "market") == "manual":
        from iff.market_data import manual_snapshot
        snap = manual_snapshot(pos["symbol"], pos["name"] or pos["symbol"],
                               pos["last_price"] or pos["entry_price"],
                               kind="bond" if pos["asset_type"] == "bond" else "stock",
                               sector=pos["sector"] or "", coupon=pos.get("coupon"),
                               maturity=pos.get("maturity"))
    params = {"query": dec["symbol"], "portfolio": dec["portfolio"], "trade": False,
              "snapshot": snap,
              "decision": dec, "manager": mgr,
              "publish": bool(d.get("publish")) and actor.is_admin,   # only admins publish
              "privacy": d.get("privacy", "private")}

    def done(manifest):
        hub.attach_episode(dec["id"], str(Path(manifest["job_dir"])))
    return jsonify({"job_id": start_job(dec["symbol"], params, on_done=done)})


# ── Publishing autopilot ──────────────────────────────────────────────────────
QUOTA = {"videos.insert": 1600, "thumbnails.set": 50, "captions.insert": 400}


def _autopilot():
    from iff.schedule import Autopilot
    return Autopilot(_ledger())


@hub_bp.route("/api/hub/autopilot")
@staff_only
def autopilot_view():
    from iff import youtube
    ap = _autopilot()
    s = ap.settings()
    p = ap.plan()
    n_shorts = len(s["short_times"])
    daily_units = QUOTA["videos.insert"] * (1 + n_shorts) + QUOTA["thumbnails.set"] + \
        (QUOTA["captions.insert"] if s["upload_captions"] else 0)
    weekly_units = QUOTA["videos.insert"] + QUOTA["thumbnails.set"]
    return jsonify({
        "settings": s, "tz": config.SCHEDULE_TZ, "channel": youtube.status(),
        "plan": {k: (v.isoformat() if hasattr(v, "isoformat") else
                     [x.isoformat() for x in v] if isinstance(v, list) else v)
                 for k, v in p.items()},
        "next_pick": ap.next_pick_preview(), "queue": ap.queue(), "runs": ap.runs(30),
        "quota": {"daily_units": daily_units, "weekly_extra": weekly_units, "limit": 10_000},
        "scheduler_running": os.getenv("IFF_SCHEDULER", "0") == "1",
    })


@hub_bp.route("/api/hub/autopilot/settings", methods=["POST"])
@staff_only
def autopilot_settings():
    if not actor_from_user().is_admin:
        return jsonify({"error": "Only an admin can change the publishing schedule"}), 403
    try:
        return jsonify(_autopilot().update_settings(**_payload()))
    except (ValueError, TypeError) as e:
        return jsonify({"error": str(e)}), 400


@hub_bp.route("/api/hub/queue", methods=["POST", "DELETE"])
@staff_only
def queue_edit():
    d = _payload()
    ap = _autopilot()
    actor = actor_from_user()
    try:
        if request.method == "DELETE":
            ap.dequeue(int(d["id"]))
        elif d.get("move"):
            ap.move(int(d["id"]), int(d["move"]))
        else:
            pk = d.get("portfolio") or None
            if pk:
                pk = config.portfolio_key(pk)
                _hub().require(actor, pk)           # managers queue only for their portfolio
            elif not actor.is_admin:
                return jsonify({"error": "Choose your portfolio for this pick"}), 400
            ap.enqueue(d.get("query", ""), pk, d.get("thesis", ""), added_by=actor.name)
    except (KeyError, ValueError) as e:
        return jsonify({"error": str(e).strip("'\"")}), 400
    except HubError as e:
        return _err(e)
    return jsonify({"queue": ap.queue()})


@hub_bp.route("/api/hub/autopilot/run", methods=["POST"])
@staff_only
def autopilot_run():
    """Start today's run now (admin). Runs in a separate process."""
    import subprocess
    import sys
    if not actor_from_user().is_admin:
        return jsonify({"error": "Only an admin can start a run"}), 403
    d = _payload()
    args = [sys.executable, "-m", "iff", "daily"]
    if d.get("force"):
        args.append("--force")
    if not d.get("publish", True):
        args.append("--no-publish")
    subprocess.Popen(args, cwd=str(config.ROOT_DIR), stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    return jsonify({"started": True})



# ── Site logins (admin) ───────────────────────────────────────────────────────
@hub_bp.route("/api/hub/users", methods=["GET", "POST", "DELETE"])
@staff_only
def users():
    from iff.accounts import AccountError, Accounts
    actor = actor_from_user()
    if not actor.is_admin:
        return jsonify({"error": "Only an admin can manage logins"}), 403
    acc = Accounts(_ledger())
    d = _payload() if request.method != "GET" else {}
    try:
        if request.method == "POST":
            action = d.get("action", "create")
            if action == "create":
                acc.create(d.get("email", ""), d.get("name", ""), d.get("password", ""),
                           is_admin=bool(d.get("is_admin")))
            elif action == "reset":
                acc.set_password(d.get("email", ""), d.get("password", ""))
            elif action == "admin":
                acc.set_admin(d.get("email", ""), bool(d.get("is_admin")))
            else:
                return jsonify({"error": f"Unknown action {action!r}"}), 400
        elif request.method == "DELETE":
            if (d.get("email") or "").strip().lower() == actor.email:
                return jsonify({"error": "You can't delete your own account"}), 400
            acc.delete(d.get("email", ""))
    except AccountError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"users": acc.list()})
