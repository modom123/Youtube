# ──────────────────────────────────────────────────────────────────────────────
# File:     tests/test_iff_server.py
# Created:  2026-12-02 02:45 UTC
# Updated:  2026-12-02 02:45 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Standalone investing site: accounts, first-run setup, sign-in,
#           access control, team-login management, YouTube connect redirect,
#           and independence from Social Optimize code.
# ──────────────────────────────────────────────────────────────────────────────
import ast
import json
from pathlib import Path

import pytest

from iff import config
from iff.accounts import AccountError, Accounts

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "site.db")
    monkeypatch.setattr(config, "BASE_URL", "http://localhost:5050")
    from iff.server import create_app
    app = create_app(start_scheduler=False)
    app.config["TESTING"] = True
    return app


def _login(c, email, pw):
    return c.post("/login", data={"email": email, "password": pw})


# ── Accounts ─────────────────────────────────────────────────────────────────
def test_accounts_rules(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "a.db")
    acc = Accounts()
    with pytest.raises(AccountError):
        acc.create("not-an-email", "x", "longenough123")
    with pytest.raises(AccountError):
        acc.create("a@x.com", "A", "short")
    u = acc.create("A@X.com", "Admin", "longenough123", is_admin=True)
    assert u.email == "a@x.com" and u.is_admin
    with pytest.raises(AccountError):
        acc.create("a@x.com", "dup", "longenough123")
    assert acc.authenticate("a@x.com", "longenough123")
    assert acc.authenticate("a@x.com", "wrong-password") is None
    with pytest.raises(AccountError):
        acc.delete("a@x.com")                                 # last admin is protected
    with pytest.raises(AccountError):
        acc.set_admin("a@x.com", False)
    assert "password_hash" not in acc.list()[0]


# ── Setup, sign-in and access ────────────────────────────────────────────────
def test_first_run_setup_then_login(site):
    c = site.test_client()
    assert c.get("/health").get_json()["status"] == "ok"
    home = c.get("/")
    assert home.status_code == 200 and b"long term" in home.data and b"EDUCATIONAL" in home.data
    assert c.get("/login").headers["Location"].endswith("/setup")      # no accounts yet
    r = c.post("/setup", data={"name": "Owner", "email": "owner@x.com",
                               "password": "correct-horse-1", "password2": "correct-horse-1"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/hub")
    assert c.get("/hub").status_code == 200
    # setup is disabled once an account exists
    assert c.post("/setup", data={"name": "x", "email": "evil@x.com", "password": "aaaaaaaaaaaa",
                                  "password2": "aaaaaaaaaaaa"}).status_code == 302
    assert Accounts().by_email("evil@x.com") is None
    c.post("/logout")
    assert c.get("/hub").status_code == 302                              # signed out
    assert _login(c, "owner@x.com", "nope-nope-nope").status_code == 200  # error shown
    r = _login(c, "owner@x.com", "correct-horse-1")
    assert r.status_code == 302


def test_login_next_is_same_site_only(site):
    Accounts().create("owner@x.com", "Owner", "correct-horse-1", is_admin=True)
    c = site.test_client()
    r = c.post("/login?next=https://evil.example/steal",
               data={"email": "owner@x.com", "password": "correct-horse-1"})
    assert r.headers["Location"].endswith("/hub")
    c.post("/logout")
    r = c.post("/login?next=/hub", data={"email": "owner@x.com", "password": "correct-horse-1"})
    assert r.headers["Location"].endswith("/hub")


def test_manager_access_and_admin_only_areas(site):
    from iff.hub import Hub
    acc = Accounts()
    acc.create("owner@x.com", "Owner", "correct-horse-1", is_admin=True)
    acc.create("pm@x.com", "PM", "correct-horse-2")
    acc.create("nobody@x.com", "Nobody", "correct-horse-3")
    Hub().set_manager("growth", "PM", "pm@x.com")
    c = site.test_client()
    _login(c, "nobody@x.com", "correct-horse-3")
    assert c.get("/hub").status_code == 403                    # login but not a manager
    c.post("/logout")
    _login(c, "pm@x.com", "correct-horse-2")
    assert c.get("/hub").status_code == 200
    ov = c.get("/api/hub/overview").get_json()
    assert ov["me"]["portfolios"] == ["growth"] and "users" not in ov
    assert c.get("/iff").status_code == 403                    # Studio is admin-only
    assert c.get("/api/hub/users").status_code == 403
    assert c.get("/oauth/youtube/start").status_code == 403


def test_admin_manages_logins(site):
    acc = Accounts()
    acc.create("owner@x.com", "Owner", "correct-horse-1", is_admin=True)
    from iff.hub import Hub
    Hub().set_manager("aggressive", "Dana", "dana@x.com")
    c = site.test_client()
    _login(c, "owner@x.com", "correct-horse-1")
    ov = c.get("/api/hub/overview").get_json()
    agg = next(p for p in ov["portfolios"] if p["key"] == "aggressive")
    assert agg["manager"]["has_login"] is False
    r = c.post("/api/hub/users", json={"action": "create", "email": "dana@x.com",
                                       "name": "Dana", "password": "temporary-pass"})
    assert r.status_code == 200
    ov = c.get("/api/hub/overview").get_json()
    assert next(p for p in ov["portfolios"] if p["key"] == "aggressive")["manager"]["has_login"]
    assert c.post("/api/hub/users", json={"action": "reset", "email": "dana@x.com",
                                          "password": "short"}).status_code == 400
    assert c.post("/api/hub/users", json={"action": "reset", "email": "dana@x.com",
                                          "password": "a-new-password"}).status_code == 200
    assert acc.authenticate("dana@x.com", "a-new-password")
    assert c.open("/api/hub/users", method="DELETE",
                  json={"email": "owner@x.com"}).status_code == 400      # not yourself
    assert c.open("/api/hub/users", method="DELETE",
                  json={"email": "dana@x.com"}).status_code == 200
    assert acc.by_email("dana@x.com") is None


def test_youtube_connect_redirects_to_google_with_pkce(site, monkeypatch):
    Accounts().create("owner@x.com", "Owner", "correct-horse-1", is_admin=True)
    monkeypatch.setattr(config, "YOUTUBE_CLIENT_ID", "cid.apps.googleusercontent.com")
    monkeypatch.setattr(config, "YOUTUBE_CLIENT_SECRET", "secret")
    c = site.test_client()
    _login(c, "owner@x.com", "correct-horse-1")
    r = c.get("/oauth/youtube/start?next=/hub")
    loc = r.headers["Location"]
    assert r.status_code == 302 and loc.startswith("https://accounts.google.com/")
    assert "redirect_uri=http%3A%2F%2Flocalhost%3A5050%2Foauth%2Fyoutube%2Fcallback" in loc
    assert "access_type=offline" in loc and "youtube.upload" in loc
    with c.session_transaction() as s:
        assert s["yt_state"] and s["yt_next"] == "/hub"


def test_hub_page_renders_on_standalone_site(site):
    Accounts().create("owner@x.com", "Owner", "correct-horse-1", is_admin=True)
    c = site.test_client()
    _login(c, "owner@x.com", "correct-horse-1")
    html = c.get("/hub").data.decode()
    assert "Investment Hub" in html and "Team logins" in html and "Sign out" in html
    assert c.get("/iff").status_code == 200
    assert json.loads(c.get("/api/hub/autopilot").data)["channel"]["connected"] is False


# ── Separation from Social Optimize ──────────────────────────────────────────
def test_iff_package_imports_nothing_from_social_optimize():
    so_modules = {"app", "config", "database", "auth", "admin", "billing", "publishers",
                  "generators", "agents", "notifications", "monetizer", "social_optimize"}
    offenders = []
    for f in (ROOT / "iff").glob("*.py"):
        for node in ast.walk(ast.parse(f.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module]
            offenders += [f"{f.name}: {n}" for n in names if n.split(".")[0] in so_modules]
    assert offenders == []


def test_social_optimize_no_longer_loads_investing_code():
    for f in ("app.py", "main.py"):
        tree = ast.parse((ROOT / f).read_text())
        mods = [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module]
        assert not [m for m in mods if m == "iff" or m.startswith("iff.")], f
    assert "/hub" not in (ROOT / "templates" / "base.html").read_text()
