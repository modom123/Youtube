# ─────────────────────────────────────────────────────────────────────────────
# File:     tests/test_youtube_publisher.py
# Created:  2026-12-03 04:45 UTC
# Purpose:  YouTube uploads use the user's connected channel (Accounts page)
#           and never fall back to an interactive browser login on the server.
# ─────────────────────────────────────────────────────────────────────────────
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture()
def ytp(monkeypatch):
    import config
    from publishers import youtube_publisher
    monkeypatch.setattr(config, "YOUTUBE_CLIENT_ID", "cid")
    monkeypatch.setattr(config, "YOUTUBE_CLIENT_SECRET", "csecret")
    monkeypatch.delenv("YOUTUBE_REFRESH_TOKEN", raising=False)
    youtube_publisher.set_user(None)
    yield youtube_publisher
    youtube_publisher.set_user(None)


def test_uses_users_connected_channel(ytp, db_conn):
    uid = db_conn.create_user(email="yt@test.com", password_hash="h")
    db_conn.upsert_account(platform="youtube", username="@mychan", access_token="at",
                           refresh_token="rt", account_id="UC1", user_id=uid)
    creds, source, account = ytp._resolve_credentials(uid)
    assert source == "account"
    assert creds.refresh_token == "rt"
    assert account["account_id"] == "UC1"


def test_thread_user_is_used_when_no_explicit_user(ytp, db_conn):
    uid = db_conn.create_user(email="yt2@test.com", password_hash="h")
    db_conn.upsert_account(platform="youtube", username="@c2", access_token="at2",
                           refresh_token="rt2", user_id=uid)
    with ytp.as_user(uid):
        _, source, _ = ytp._resolve_credentials()
    assert source == "account"


def test_user_without_youtube_gets_clear_error(ytp, db_conn):
    uid = db_conn.create_user(email="yt3@test.com", password_hash="h")
    with pytest.raises(ytp.YouTubeNotConnected, match="Connect YouTube"):
        ytp._resolve_credentials(uid)


def test_never_opens_browser_on_server(ytp, db_conn, monkeypatch, tmp_path):
    import config
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "YOUTUBE_TOKEN_FILE", tmp_path / "missing.json")
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with patch("google_auth_oauthlib.flow.InstalledAppFlow.from_client_config") as flow:
        with pytest.raises(ytp.YouTubeNotConnected):
            ytp._resolve_credentials()
    flow.assert_not_called()


def test_env_refresh_token_fallback(ytp, monkeypatch):
    monkeypatch.setenv("YOUTUBE_REFRESH_TOKEN", "env_rt")
    creds, source, _ = ytp._resolve_credentials()
    assert source == "env" and creds.refresh_token == "env_rt"


def test_reconnect_without_refresh_token_keeps_old_one(db_conn):
    uid = db_conn.create_user(email="yt4@test.com", password_hash="h")
    db_conn.upsert_account(platform="youtube", username="@c4", access_token="a1",
                           refresh_token="keep_me", user_id=uid)
    db_conn.upsert_account(platform="youtube", username="@c4", access_token="a2",
                           refresh_token=None, user_id=uid)
    acct = [a for a in db_conn.get_accounts(user_id=uid) if a["platform"] == "youtube"][0]
    assert acct["refresh_token"] == "keep_me" and acct["access_token"] == "a2"


def test_scheduled_post_failure_is_not_marked_posted(app, tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    import app as app_module
    with patch("social_optimize.publish_to_platforms",
               return_value={"youtube": {"error": "YouTube is not connected"}}) as pub:
        with pytest.raises(RuntimeError, match="not connected"):
            app_module._execute_scheduled_post(
                {"video_path": str(video), "platform": "youtube", "user_id": 7})
    assert pub.call_args.kwargs["user_id"] == 7


def test_upload_reports_forced_private(ytp):
    yt = MagicMock()
    req = MagicMock()
    req.next_chunk.return_value = (None, {"id": "vid1"})
    yt.videos.return_value.insert.return_value = req
    yt.videos.return_value.list.return_value.execute.return_value = {
        "items": [{"status": {"privacyStatus": "private"}}]}
    with patch.object(ytp, "_get_authenticated_service", return_value=yt), \
         patch("googleapiclient.http.MediaFileUpload"):
        res = ytp.upload_video("v.mp4", "t", "d", [], privacy="public", user_id=1)
    assert res["privacy"] == "private" and res["requested_privacy"] == "public"
    assert "audit" in res["warning"]
