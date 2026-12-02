# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/youtube.py
# Created:  2026-12-01 11:05 UTC
# Updated:  2026-12-02 01:45 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Publish to @investingforthefuture2050: credentials from the channel
#           connected on the investing site (Hub → Publishing → Connect
#           YouTube), channel-identity guard, scheduled uploads, captions.
# ──────────────────────────────────────────────────────────────────────────────
"""YouTube publishing for the channel.

Credentials come from the channel connected on the investing site itself
(Hub → Publishing → Connect YouTube, stored by `iff.accounts`). Before every
upload the authenticated channel's handle is checked against
config.YOUTUBE_CHANNEL_HANDLE, so the engine can never post to another channel.
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from iff import compliance, config
from iff.upload import upload_video

log = logging.getLogger("iff.youtube")


class YouTubeError(RuntimeError):
    pass


def _norm(handle: str) -> str:
    return (handle or "").strip().lower().lstrip("@")


def find_account() -> dict | None:
    """The connected channel's stored tokens (or None)."""
    try:
        from iff.accounts import Accounts
        ch = Accounts().channel()
    except Exception as e:  # noqa: BLE001
        log.warning("cannot read the connected channel: %s", e)
        return None
    if ch and ch.get("refresh_token"):
        return ch
    return None


def credentials(acct: dict):
    import google.oauth2.credentials
    return google.oauth2.credentials.Credentials(
        token=acct.get("access_token"), refresh_token=acct.get("refresh_token"),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=config.YOUTUBE_CLIENT_ID, client_secret=config.YOUTUBE_CLIENT_SECRET,
        scopes=config.YOUTUBE_SCOPES)


def service():
    """Authenticated YouTube client for our channel."""
    acct = find_account()
    if not acct:
        raise YouTubeError(
            f"YouTube channel {config.YOUTUBE_CHANNEL_HANDLE} is not connected. Open Hub → "
            "Publishing → Connect YouTube and sign in with the channel's Google account.")
    import googleapiclient.discovery
    return googleapiclient.discovery.build("youtube", "v3", credentials=credentials(acct),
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
           "client_configured": bool(config.YOUTUBE_CLIENT_ID and config.YOUTUBE_CLIENT_SECRET)}
    acct = find_account()
    if not acct:
        out["message"] = ("Not connected. Click Connect YouTube and sign in with the Google "
                          f"account that owns {config.YOUTUBE_CHANNEL_HANDLE}.")
        return out
    ok = _norm(acct.get("handle")) == _norm(config.YOUTUBE_CHANNEL_HANDLE)
    out.update(connected=ok, account=acct.get("title"), handle_connected=acct.get("handle"),
               subscribers=acct.get("subscribers"), updated_at=acct.get("updated_at"))
    if not ok:
        out["message"] = (f"Connected channel is {acct.get('handle') or acct.get('title')}, not "
                          f"{config.YOUTUBE_CHANNEL_HANDLE}. Connect again with the right "
                          "Google account.")
    return out


def _rfc3339(dt: datetime | None) -> str | None:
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
    yt = yt or service()
    channel = verify_channel(yt)
    flags = compliance.youtube_flags()
    schedule = privacy == "public" and episode_at is not None
    up_privacy = "private" if schedule else privacy
    desc = Path(manifest["files"]["description"]).read_text()
    res: dict = {"channel": channel, "shorts": []}
    ep = upload_video(yt, Path(manifest["files"]["video"]), manifest["title"], desc,
                      manifest.get("tags", []),
                      thumbnail_path=Path(manifest["files"]["thumbnail"]),
                      privacy=up_privacy, category_id=flags["category_id"],
                      contains_synthetic_media=flags["contains_synthetic_media"],
                      publish_at=_rfc3339(episode_at) if schedule else None)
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
        r = upload_video(yt, Path(sh["video"]), sh["title"], sdesc,
                         manifest.get("tags", [])[:10],
                         privacy="private" if at else privacy, is_short=True,
                         category_id=flags["category_id"],
                         contains_synthetic_media=flags["contains_synthetic_media"],
                         publish_at=_rfc3339(at))
        r["publish_at"] = _rfc3339(at)
        res["shorts"].append(r)
    return res


def publish_weekly(manifest: dict, *, privacy: str = "public",
                   at: datetime | None = None, yt=None) -> dict:
    yt = yt or service()
    verify_channel(yt)
    flags = compliance.youtube_flags()
    schedule = privacy == "public" and at is not None
    desc = Path(manifest["description"]).read_text()
    r = upload_video(yt, Path(manifest["video"]), manifest["title"], desc,
                     ["investing", "portfolio update", "model portfolio", "S&P 500"],
                     thumbnail_path=Path(manifest["thumbnail"]),
                     privacy="private" if schedule else privacy,
                     category_id=flags["category_id"],
                     contains_synthetic_media=flags["contains_synthetic_media"],
                     publish_at=_rfc3339(at) if schedule else None)
    r["publish_at"] = _rfc3339(at) if schedule else None
    return r
