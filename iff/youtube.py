# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/youtube.py
# Created:  2026-12-01 11:05 UTC
# Updated:  2026-12-01 11:05 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Publish to @investingforthefuture2050: credentials from the channel
#           connected in the dashboard, channel-identity guard, scheduled
#           (publishAt) uploads for the episode + Shorts, caption upload.
# ──────────────────────────────────────────────────────────────────────────────
"""YouTube publishing for the channel.

Credentials come from the YouTube account connected in the dashboard
(Accounts → Connect YouTube, stored in `social_accounts`), matched by the
channel handle in config.YOUTUBE_CHANNEL_HANDLE. Before every upload the
authenticated channel is checked, so the engine can never post to another
channel connected in the same dashboard.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Optional

from iff import compliance, config

log = logging.getLogger("iff.youtube")


class YouTubeError(RuntimeError):
    pass


def _norm(handle: str) -> str:
    return (handle or "").strip().lower().lstrip("@")


def find_account() -> Optional[dict]:
    """The connected dashboard account for our channel handle (or None)."""
    try:
        import database as db
        rows = db.get_accounts()
    except Exception as e:  # noqa: BLE001
        log.warning("cannot read connected accounts: %s", e)
        return None
    want = _norm(config.YOUTUBE_CHANNEL_HANDLE)
    for r in rows:
        if r.get("platform") != "youtube" or not r.get("refresh_token"):
            continue
        if want in (_norm(r.get("username")), _norm(r.get("display_name"))):
            return r
    return None


def service():
    """Authenticated YouTube client for our channel."""
    acct = find_account()
    if not acct:
        raise YouTubeError(
            f"YouTube channel {config.YOUTUBE_CHANNEL_HANDLE} is not connected. In the dashboard "
            "go to Accounts → Connect YouTube and sign in with the channel's Google account.")
    import google.oauth2.credentials
    import googleapiclient.discovery
    import config as app_config
    creds = google.oauth2.credentials.Credentials(
        token=acct.get("access_token"), refresh_token=acct.get("refresh_token"),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=app_config.YOUTUBE_CLIENT_ID, client_secret=app_config.YOUTUBE_CLIENT_SECRET,
        scopes=app_config.YOUTUBE_SCOPES)
    return googleapiclient.discovery.build("youtube", "v3", credentials=creds,
                                           cache_discovery=False)


def verify_channel(yt) -> dict:
    """Confirm the credentials belong to our channel. Returns channel info."""
    res = yt.channels().list(part="snippet,statistics,status", mine=True).execute()
    items = res.get("items") or []
    if not items:
        raise YouTubeError("The connected Google account has no YouTube channel")
    ch = items[0]
    handle = ch["snippet"].get("customUrl", "")
    if _norm(handle) != _norm(config.YOUTUBE_CHANNEL_HANDLE):
        raise YouTubeError(f"Connected channel is {handle or ch['snippet'].get('title')}, not "
                           f"{config.YOUTUBE_CHANNEL_HANDLE}; refusing to upload")
    return {"id": ch["id"], "handle": handle, "title": ch["snippet"].get("title"),
            "subscribers": ch.get("statistics", {}).get("subscriberCount"),
            "videos": ch.get("statistics", {}).get("videoCount")}


def status() -> dict:
    """Connection status for the Hub (never raises)."""
    out = {"handle": config.YOUTUBE_CHANNEL_HANDLE, "connected": False,
           "client_configured": bool(os.getenv("YOUTUBE_CLIENT_ID"))}
    acct = find_account()
    if not acct:
        out["message"] = ("Not connected. Accounts → Connect YouTube, then sign in with the "
                          f"Google account that owns {config.YOUTUBE_CHANNEL_HANDLE}.")
        return out
    out.update(connected=True, account=acct.get("display_name") or acct.get("username"),
               subscribers=acct.get("followers"))
    return out


def _rfc3339(dt: datetime | None) -> Optional[str]:
    return dt.isoformat() if dt else None


def upload_captions(yt, video_id: str, srt_path: Path, language: str = "en") -> None:
    import googleapiclient.http
    yt.captions().insert(
        part="snippet",
        body={"snippet": {"videoId": video_id, "language": language, "name": "English",
                          "isDraft": False}},
        media_body=googleapiclient.http.MediaFileUpload(str(srt_path),
                                                        mimetype="application/octet-stream"),
    ).execute()


def publish_manifest(manifest: dict, *, privacy: str = "public",
                     episode_at: datetime | None = None,
                     short_times: list[datetime] | None = None,
                     captions: bool = True, yt=None) -> dict:
    """Upload a rendered pick (episode + Shorts). With privacy='public' and times
    given, videos upload as private and YouTube publishes them at those times."""
    from publishers.youtube_publisher import upload_video
    yt = yt or service()
    channel = verify_channel(yt)
    flags = compliance.youtube_flags()
    schedule = privacy == "public" and episode_at is not None
    up_privacy = "private" if schedule else privacy
    desc = Path(manifest["files"]["description"]).read_text()
    res: dict = {"channel": channel, "shorts": []}
    ep = upload_video(Path(manifest["files"]["video"]), manifest["title"], desc,
                      manifest.get("tags", []),
                      thumbnail_path=Path(manifest["files"]["thumbnail"]),
                      privacy=up_privacy, category_id=flags["category_id"],
                      contains_synthetic_media=flags["contains_synthetic_media"],
                      publish_at=_rfc3339(episode_at) if schedule else None, service=yt)
    ep["publish_at"] = _rfc3339(episode_at) if schedule else None
    res["episode"] = ep
    if captions and manifest["files"].get("captions"):
        try:
            upload_captions(yt, ep["video_id"], Path(manifest["files"]["captions"]))
            ep["captions"] = True
        except Exception as e:  # noqa: BLE001
            log.warning("caption upload failed: %s", e)
            ep["captions"] = f"failed: {e}"
    times = short_times or []
    for i, sh in enumerate(manifest.get("shorts", [])):
        at = times[i] if schedule and i < len(times) else None
        sdesc = (compliance.description_header() + f"{sh['title']}\n\nFull episode: "
                 f"{ep['url']}\n\n" + config.DISCLAIMER_TEXT)
        r = upload_video(Path(sh["video"]), sh["title"], sdesc, manifest.get("tags", [])[:10],
                         privacy="private" if at else privacy, is_short=True,
                         category_id=flags["category_id"],
                         contains_synthetic_media=flags["contains_synthetic_media"],
                         publish_at=_rfc3339(at), service=yt)
        r["publish_at"] = _rfc3339(at)
        res["shorts"].append(r)
    return res


def publish_weekly(manifest: dict, *, privacy: str = "public",
                   at: datetime | None = None, yt=None) -> dict:
    from publishers.youtube_publisher import upload_video
    yt = yt or service()
    verify_channel(yt)
    flags = compliance.youtube_flags()
    schedule = privacy == "public" and at is not None
    desc = Path(manifest["description"]).read_text()
    r = upload_video(Path(manifest["video"]), manifest["title"], desc,
                     ["investing", "portfolio update", "model portfolio", "S&P 500"],
                     thumbnail_path=Path(manifest["thumbnail"]),
                     privacy="private" if schedule else privacy,
                     category_id=flags["category_id"],
                     contains_synthetic_media=flags["contains_synthetic_media"],
                     publish_at=_rfc3339(at) if schedule else None, service=yt)
    r["publish_at"] = _rfc3339(at) if schedule else None
    return r
