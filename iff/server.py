# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/server.py
# Created:  2026-12-02 02:00 UTC
# Updated:  2026-12-02 02:00 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Standalone web app for investing4thefuture.com: homepage, its own
#           sign-in (first-run admin setup), YouTube channel connect (OAuth),
#           Investment Hub, Investing Studio, health check, daily scheduler.
#           Run: gunicorn -c gunicorn.conf.py iff.server:app
#           (Docker/Railway: set APP_MODULE=iff.server:app)
# ──────────────────────────────────────────────────────────────────────────────
from __future__ import annotations

import logging
import os
from pathlib import Path
from urllib.parse import urlparse

import requests
from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_login import (
    LoginManager,
    current_user,
    login_required,
    login_user,
    logout_user,
)

from iff import config
from iff.accounts import AccountError, Accounts

log = logging.getLogger("iff.server")
HERE = Path(__file__).resolve().parent


def _safe_next(target: str | None) -> str:
    """Only allow same-site relative redirects."""
    if not target:
        return ""
    p = urlparse(target)
    if p.scheme or p.netloc or not target.startswith("/") or target.startswith("//"):
        return ""
    return target


def create_app(start_scheduler: bool = True) -> Flask:
    app = Flask(__name__, template_folder=str(HERE / "templates"),
                static_folder=str(config.ROOT_DIR / "static"), static_url_path="/static")
    app.secret_key = config.secret_key()
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=config.BASE_URL.startswith("https://"),
        REMEMBER_COOKIE_SAMESITE="Lax",
    )
    if config.BASE_URL.startswith("https://"):
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    lm = LoginManager(app)
    lm.login_view = "login"
    lm.login_message = "Please sign in."

    @lm.user_loader
    def _load(uid):
        return Accounts().get(uid)

    @lm.unauthorized_handler
    def _unauth():
        if request.path.startswith("/api/"):
            return jsonify({"error": "Please sign in again"}), 401
        return redirect(url_for("login", next=request.full_path.rstrip("?")))

    from iff.hub_web import hub_bp
    from iff.web import iff_bp
    app.register_blueprint(iff_bp)
    app.register_blueprint(hub_bp)

    @app.context_processor
    def _ctx():
        return {"channel": config.CHANNEL_NAME, "site_url": config.SITE_URL,
                "youtube_url": config.YOUTUBE_URL, "tagline": config.CHANNEL_TAGLINE,
                "mission": config.CHANNEL_MISSION, "disclaimer": config.DISCLAIMER_TEXT}

    # ── Public ────────────────────────────────────────────────────────────────
    @app.route("/health")
    def health():
        return jsonify({"status": "ok", "app": "investing-for-your-future"})

    @app.route("/")
    def home():
        from iff.ledger import Ledger
        try:
            board = Ledger().scoreboard()
        except Exception:  # noqa: BLE001
            board = []
        return render_template("home.html", board=board, portfolios=config.PORTFOLIOS)

    # ── Sign-in ───────────────────────────────────────────────────────────────
    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        acc = Accounts()
        if acc.count() > 0:
            flash("Setup is already complete — sign in.", "info")
            return redirect(url_for("login"))
        if request.method == "POST":
            if request.form.get("password") != request.form.get("password2"):
                flash("Passwords do not match.", "error")
            else:
                try:
                    user = acc.create(request.form.get("email", ""), request.form.get("name", ""),
                                      request.form.get("password", ""), is_admin=True)
                    login_user(user, remember=True)
                    return redirect(url_for("hub.page"))
                except AccountError as e:
                    flash(str(e), "error")
        return render_template("setup.html")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        acc = Accounts()
        if acc.count() == 0:
            return redirect(url_for("setup"))
        if current_user.is_authenticated:
            return redirect(url_for("hub.page"))
        if request.method == "POST":
            user = acc.authenticate(request.form.get("email", ""), request.form.get("password", ""))
            if user:
                login_user(user, remember=bool(request.form.get("remember")))
                return redirect(_safe_next(request.args.get("next")) or url_for("hub.page"))
            flash("Wrong email or password.", "error")
        return render_template("login.html")

    @app.route("/logout", methods=["POST", "GET"])
    def logout():
        logout_user()
        return redirect(url_for("home"))

    # ── YouTube channel connect (admin) ───────────────────────────────────────
    def _flow(state=None):
        from google_auth_oauthlib.flow import Flow
        redirect_uri = config.BASE_URL + "/oauth/youtube/callback"
        return Flow.from_client_config(
            {"web": {"client_id": config.YOUTUBE_CLIENT_ID,
                     "client_secret": config.YOUTUBE_CLIENT_SECRET,
                     "redirect_uris": [redirect_uri],
                     "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                     "token_uri": "https://oauth2.googleapis.com/token"}},
            scopes=config.YOUTUBE_SCOPES, redirect_uri=redirect_uri, state=state)

    @app.route("/oauth/youtube/start")
    @login_required
    def youtube_start():
        if not current_user.is_admin:
            abort(403)
        if not (config.YOUTUBE_CLIENT_ID and config.YOUTUBE_CLIENT_SECRET):
            flash("YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET are not set on the server.", "error")
            return redirect(url_for("hub.page"))
        flow = _flow()
        auth_url, state = flow.authorization_url(prompt="consent", access_type="offline",
                                                 include_granted_scopes="true")
        session["yt_state"] = state
        # google-auth-oauthlib adds PKCE; the callback must reuse this verifier.
        session["yt_verifier"] = getattr(flow, "code_verifier", None)
        session["yt_next"] = _safe_next(request.args.get("next")) or "/hub"
        return redirect(auth_url)

    @app.route("/oauth/youtube/callback")
    @login_required
    def youtube_callback():
        if not current_user.is_admin:
            abort(403)
        nxt = session.pop("yt_next", "/hub")
        try:
            flow = _flow(state=session.pop("yt_state", None))
            flow.code_verifier = session.pop("yt_verifier", None)
            auth_response = request.url
            if config.BASE_URL.startswith("https://") and auth_response.startswith("http://"):
                auth_response = "https://" + auth_response[len("http://"):]
            flow.fetch_token(authorization_response=auth_response, timeout=30)
            creds = flow.credentials
            r = requests.get("https://www.googleapis.com/youtube/v3/channels",
                             params={"part": "snippet,statistics", "mine": "true"},
                             headers={"Authorization": f"Bearer {creds.token}"}, timeout=15)
            r.raise_for_status()
            items = r.json().get("items") or []
            if not items:
                raise AccountError("That Google account has no YouTube channel.")
            ch = items[0]
            Accounts().save_channel(
                channel_id=ch["id"], handle=ch["snippet"].get("customUrl", ""),
                title=ch["snippet"].get("title", ""),
                subscribers=int(ch.get("statistics", {}).get("subscriberCount", 0) or 0),
                access_token=creds.token, refresh_token=creds.refresh_token or "",
                connected_by=current_user.email)
            flash(f"Connected {ch['snippet'].get('customUrl') or ch['snippet'].get('title')}.",
                  "info")
        except Exception as e:
            log.exception("YouTube connect failed")
            flash(f"YouTube connection failed: {e}", "error")
        return redirect(nxt)

    @app.post("/oauth/youtube/disconnect")
    @login_required
    def youtube_disconnect():
        if not current_user.is_admin:
            abort(403)
        Accounts().disconnect_channel()
        return redirect("/hub")

    if start_scheduler:
        from iff.schedule import start_background_scheduler
        start_background_scheduler()
    return app


app = create_app(start_scheduler=os.getenv("IFF_NO_SCHEDULER") != "1")
