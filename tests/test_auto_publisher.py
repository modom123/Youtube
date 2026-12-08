# ─────────────────────────────────────────────────────────────────────────────
# File:     tests/test_auto_publisher.py
# Created:  2026-12-03 05:20 UTC
# Purpose:  Auto-publish finished videos to YouTube (now / daily modes).
# ─────────────────────────────────────────────────────────────────────────────
from datetime import datetime
from unittest.mock import patch


def _setup(db, tmp_path, mode="now", connected=True, enabled=1, fmt="short"):
    uid = db.create_user(email=f"ap_{mode}_{connected}_{enabled}@t.com", password_hash="h")
    db.update_user(uid, auto_publish_youtube=enabled, auto_publish_privacy="unlisted",
                   auto_publish_mode=mode, auto_publish_time="15:00")
    if connected:
        db.upsert_account(platform="youtube", username="@c", access_token="a",
                          refresh_token="r", user_id=uid)
    video = tmp_path / f"v_{uid}.mp4"
    video.write_bytes(b"x")
    jid = db.create_job(topic="Dividend stocks 101", format=fmt, platforms=[], audience="",
                        voice="", style="", privacy="private", user_id=uid)
    db.update_job(jid, status="done", video_path=str(video), title="Dividend Stocks 101")
    return uid, jid


def test_off_does_nothing(db_conn, tmp_path):
    from auto_publisher import maybe_auto_publish
    uid, jid = _setup(db_conn, tmp_path, enabled=0)
    with patch("social_optimize.publish_to_platforms") as pub:
        assert maybe_auto_publish(jid, uid) is None
    pub.assert_not_called()


def test_now_uploads_with_user_settings(db_conn, tmp_path):
    from auto_publisher import maybe_auto_publish
    uid, jid = _setup(db_conn, tmp_path)
    with patch("social_optimize.publish_to_platforms",
               return_value={"youtube": {"video_id": "v1", "url": "https://youtube.com/watch?v=v1"}}) as pub:
        res = maybe_auto_publish(jid, uid)
    kw = pub.call_args.kwargs
    assert kw["platforms"] == ["youtube"] and kw["privacy"] == "unlisted"
    assert kw["user_id"] == uid and kw["is_short"] is True
    assert kw["title"] == "Dividend Stocks 101"
    assert res["video_id"] == "v1"
    assert db_conn.get_job(jid)["publish_results"]["youtube"]["video_id"] == "v1"
    # running again must not upload twice
    with patch("social_optimize.publish_to_platforms") as pub2:
        assert maybe_auto_publish(jid, uid) is None
    pub2.assert_not_called()


def test_not_connected_is_recorded_not_uploaded(db_conn, tmp_path):
    from auto_publisher import maybe_auto_publish
    uid, jid = _setup(db_conn, tmp_path, connected=False)
    with patch("social_optimize.publish_to_platforms") as pub:
        res = maybe_auto_publish(jid, uid)
    pub.assert_not_called()
    assert res["status"] == "skipped" and "Connect YouTube" in res["reason"]


def test_daily_mode_queues_and_spreads_out(db_conn, tmp_path):
    from auto_publisher import maybe_auto_publish
    uid, jid = _setup(db_conn, tmp_path, mode="daily")
    jid2 = db_conn.create_job(topic="t2", format="long", platforms=[], audience="", voice="",
                              style="", privacy="private", user_id=uid)
    v2 = tmp_path / "v2.mp4"
    v2.write_bytes(b"x")
    db_conn.update_job(jid2, status="done", video_path=str(v2))
    with patch("social_optimize.publish_to_platforms") as pub:
        r1 = maybe_auto_publish(jid, uid)
        r2 = maybe_auto_publish(jid2, uid)
    pub.assert_not_called()
    assert r1["status"] == r2["status"] == "scheduled"
    t1 = datetime.fromisoformat(r1["scheduled_at"].rstrip("Z"))
    t2 = datetime.fromisoformat(r2["scheduled_at"].rstrip("Z"))
    assert (t1.hour, t1.minute) == (15, 0)
    assert (t2 - t1).days == 1
    posts = db_conn.get_scheduled_posts(user_id=uid, status="pending")
    assert len(posts) == 2 and all(p["privacy"] == "unlisted" for p in posts)


def test_audio_only_job_is_skipped(db_conn, tmp_path):
    from auto_publisher import maybe_auto_publish
    uid, jid = _setup(db_conn, tmp_path)
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    db_conn.update_job(jid, video_path=str(audio))
    with patch("social_optimize.publish_to_platforms") as pub:
        assert maybe_auto_publish(jid, uid) is None
    pub.assert_not_called()


def test_settings_api_saves_auto_publish(auth_client, test_user, db_conn):
    resp = auth_client.post("/api/settings", json={
        "auto_publish_youtube": True, "auto_publish_privacy": "public",
        "auto_publish_mode": "daily", "auto_publish_time": "9:05"})
    assert resp.status_code == 200
    u = db_conn.get_user_by_email("test@example.com")
    assert u["auto_publish_youtube"] == 1 and u["auto_publish_mode"] == "daily"
    assert u["auto_publish_time"] == "09:05"
    assert auth_client.get("/settings").status_code == 200
