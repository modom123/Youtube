# ─────────────────────────────────────────────────────────────────────────────
# File:     auto_publisher.py
# Created:  2026-12-03 05:05 UTC
# Purpose:  Auto-publish finished videos to the user's connected YouTube
#           channel. Called from every generator (main pipeline, Studio,
#           Hollywood, batch, commercial, editing room) when a job finishes.
#           (Importable module, so the filename carries no timestamp.)
# ─────────────────────────────────────────────────────────────────────────────
"""
User settings (users table):
    auto_publish_youtube  0/1
    auto_publish_privacy  public | unlisted | private
    auto_publish_mode     now   -> upload as soon as the video is ready
                          daily -> queue one upload per day at auto_publish_time (UTC),
                                   so a batch is spread out instead of dumped at once
    auto_publish_time     "HH:MM" UTC, used by daily mode
"""
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import database as db

VALID_PRIVACY = ("public", "unlisted", "private")
VALID_MODES = ("now", "daily")
SHORT_FORMATS = ("short", "reel", "shorts")
VIDEO_EXTS = (".mp4", ".mov", ".webm", ".mkv", ".avi")


def _log(msg: str) -> None:
    print(f"[auto-publish] {msg}")


def _youtube_connected(user_id: int) -> bool:
    return any(a.get("platform") == "youtube" and a.get("is_active", 1)
               and (a.get("refresh_token") or a.get("access_token"))
               for a in db.get_accounts(user_id=user_id))


def _publish_results(job: dict) -> dict:
    res = job.get("publish_results") or {}
    if isinstance(res, str):
        try:
            res = json.loads(res)
        except ValueError:
            res = {}
    return res if isinstance(res, dict) else {}


def _record(job_id: int, job: dict, result: dict) -> None:
    res = _publish_results(job)
    res["youtube"] = result
    db.update_job(job_id, publish_results=res)


def load_metadata(job: dict) -> dict:
    """Title, description, hashtags and keywords for a job (manifest when available)."""
    meta = {"title": job.get("title") or job.get("topic") or "New video",
            "description": job.get("description") or "",
            "hashtags": [], "keywords": []}
    path = job.get("manifest_path")
    if path and Path(path).exists():
        try:
            m = json.loads(Path(path).read_text())
            seo = m.get("seo") or {}
            meta["title"] = m.get("title") or seo.get("title_final") or meta["title"]
            meta["description"] = meta["description"] or m.get("description") or seo.get("description") or ""
            meta["hashtags"] = m.get("hashtags") or seo.get("hashtags") or []
            meta["keywords"] = m.get("keywords") or seo.get("tags") or []
        except (ValueError, OSError):
            pass
    if not meta["description"]:
        meta["description"] = meta["title"]
    return meta


def next_daily_slot(user_id: int, time_utc: str, now: datetime | None = None) -> datetime:
    """Next free daily slot at time_utc, after any YouTube post already queued for this user."""
    # naive UTC, matching how scheduled_posts.scheduled_at is stored and compared
    now = now or datetime.now(UTC).replace(tzinfo=None)
    try:
        hh, mm = (int(x) for x in (time_utc or "15:00").split(":"))
    except ValueError:
        hh, mm = 15, 0
    slot = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if slot <= now:
        slot += timedelta(days=1)
    queued = [p for p in db.get_scheduled_posts(user_id=user_id, status="pending")
              if p.get("platform") == "youtube"]
    if queued:
        latest = max(datetime.fromisoformat(str(p["scheduled_at"]).replace("Z", "")) for p in queued)
        while slot <= latest:
            slot += timedelta(days=1)
    return slot


def maybe_auto_publish(job_id: int, user_id: int):
    """Publish or queue a finished job to YouTube if the user has auto-publish on.

    Never raises: auto-publish problems must not fail the video job itself.
    Returns the result dict recorded on the job, or None if nothing was done.
    """
    try:
        return _auto_publish(job_id, user_id)
    except Exception as e:  # noqa: BLE001 — must never break the calling job
        _log(f"job #{job_id}: unexpected error {e}")
        return None


def _auto_publish(job_id: int, user_id: int):
    if not user_id or not job_id:
        return None
    user = db.get_user_by_id(user_id)
    if not user or not user.get("auto_publish_youtube"):
        return None
    job = db.get_job(job_id)
    if not job:
        return None

    existing = _publish_results(job).get("youtube") or {}
    if existing.get("video_id") or existing.get("status") == "scheduled":
        return None  # already uploaded (e.g. YouTube was picked at creation) or queued

    video_path = job.get("video_path")
    if not video_path or not Path(video_path).exists() or Path(video_path).suffix.lower() not in VIDEO_EXTS:
        return None  # audio-only or missing output: nothing to upload

    if not _youtube_connected(user_id):
        result = {"status": "skipped", "reason": "Auto-publish is on but YouTube is not connected. "
                                                 "Go to Accounts → Connect YouTube."}
        _record(job_id, job, result)
        _notify(user_id, "schedule_error", {"platform": "youtube", "error": result["reason"]})
        return result

    privacy = user.get("auto_publish_privacy") or "public"
    if privacy not in VALID_PRIVACY:
        privacy = "public"
    mode = user.get("auto_publish_mode") or "now"

    if mode == "daily":
        slot = next_daily_slot(user_id, user.get("auto_publish_time"))
        post_id = db.create_scheduled_post(user_id=user_id, job_id=job_id, platform="youtube",
                                           scheduled_at=slot.isoformat(), privacy=privacy)
        result = {"status": "scheduled", "scheduled_at": slot.isoformat() + "Z",
                  "post_id": post_id, "privacy": privacy}
        _record(job_id, job, result)
        _log(f"job #{job_id}: queued for YouTube at {slot.isoformat()} UTC")
        return result

    import social_optimize
    meta = load_metadata(job)
    results = social_optimize.publish_to_platforms(
        video_path=video_path, title=meta["title"], description=meta["description"],
        hashtags=meta["hashtags"], keywords=meta["keywords"], platforms=["youtube"],
        privacy=privacy, is_short=(job.get("format") in SHORT_FORMATS),
        user_id=user_id, thumbnail_path=job.get("thumbnail_path"),
    )
    result = results.get("youtube") or {"error": "No result from YouTube publisher"}
    _record(job_id, job, result)
    if result.get("error"):
        _log(f"job #{job_id}: YouTube upload failed: {result['error']}")
        _notify(user_id, "schedule_error", {"platform": "youtube", "error": result["error"]})
    else:
        _log(f"job #{job_id}: published {result.get('url')}")
        _notify(user_id, "schedule_posted", {"platform": "youtube", "job_id": job_id})
    return result


def _notify(user_id: int, event: str, data: dict) -> None:
    try:
        from notifications import send_notification
        send_notification(user_id, event, data)
    except Exception as e:  # noqa: BLE001 — notifications are best-effort
        _log(f"notification failed: {e}")
