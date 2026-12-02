# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/upload.py
# Created:  2026-12-02 01:40 UTC
# Updated:  2026-12-02 01:40 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Self-contained YouTube Data API upload (video, thumbnail, AI
#           disclosure, scheduled publish) so the investing app has no
#           dependency on Social Optimize's code.
# ──────────────────────────────────────────────────────────────────────────────
from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger("iff.upload")


def upload_video(service, video_path: Path, title: str, description: str, tags: list[str],
                 *, thumbnail_path: Path | None = None, privacy: str = "private",
                 is_short: bool = False, category_id: str = "27",
                 contains_synthetic_media: bool | None = None,
                 publish_at: str | None = None) -> dict:
    """Upload one video with an authenticated YouTube client. Returns ids/urls."""
    import googleapiclient.http

    status: dict = {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}
    if contains_synthetic_media is not None:
        status["containsSyntheticMedia"] = bool(contains_synthetic_media)
    if publish_at:
        status["privacyStatus"] = "private"          # YouTube publishes it at publishAt
        status["publishAt"] = publish_at
    body = {
        "snippet": {"title": title[:100],
                    "description": description + ("\n\n#Shorts" if is_short else ""),
                    "tags": tags[:500], "categoryId": category_id},
        "status": status,
    }
    media = googleapiclient.http.MediaFileUpload(str(video_path), mimetype="video/mp4",
                                                 resumable=True, chunksize=5 * 1024 * 1024)
    request = service.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        progress, response = request.next_chunk()
        if progress:
            log.info("upload %s: %d%%", Path(video_path).name, int(progress.progress() * 100))
    vid = response["id"]
    if thumbnail_path and Path(thumbnail_path).exists():
        try:
            service.thumbnails().set(
                videoId=vid,
                media_body=googleapiclient.http.MediaFileUpload(str(thumbnail_path))).execute()
        except Exception as e:  # noqa: BLE001 — custom thumbnails need a verified channel
            log.warning("thumbnail upload failed for %s: %s", vid, e)
    return {"platform": "youtube", "video_id": vid,
            "url": f"https://youtube.com/watch?v={vid}",
            "short_url": f"https://youtube.com/shorts/{vid}" if is_short else None,
            "privacy": status["privacyStatus"]}
