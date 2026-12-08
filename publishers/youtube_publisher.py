"""Upload videos to YouTube using the YouTube Data API v3."""
import json
import os
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

import google.auth.exceptions
import google.auth.transport.requests
import google.oauth2.credentials
import google_auth_oauthlib.flow
import googleapiclient.discovery
import googleapiclient.http

import config

# ── Which user's YouTube channel to use ─────────────────────────────────────
# Web jobs run in background threads, so the active user is kept per-thread.
_ctx = threading.local()


def set_user(user_id: int | None) -> None:
    """Use this user's connected YouTube channel for uploads on the current thread."""
    _ctx.user_id = user_id


@contextmanager
def as_user(user_id: int | None):
    prev = getattr(_ctx, "user_id", None)
    _ctx.user_id = user_id
    try:
        yield
    finally:
        _ctx.user_id = prev


class YouTubeNotConnected(RuntimeError):
    pass


def _token_file() -> Path:
    # DATA_DIR is the persistent disk on Render; BASE_DIR is wiped on every deploy.
    return Path(config.DATA_DIR) / "youtube_token.json"


def _make_creds(token, refresh_token):
    return google.oauth2.credentials.Credentials(
        token=token,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=config.YOUTUBE_CLIENT_ID,
        client_secret=config.YOUTUBE_CLIENT_SECRET,
        scopes=config.YOUTUBE_SCOPES,
    )


def _account_for_user(user_id: int) -> dict | None:
    import database as db
    accounts = [a for a in db.get_accounts(user_id=user_id)
                if a.get("platform") == "youtube" and a.get("is_active", 1)
                and (a.get("refresh_token") or a.get("access_token"))]
    accounts.sort(key=lambda a: bool(a.get("refresh_token")), reverse=True)
    return accounts[0] if accounts else None


def _save_refreshed(source: str, account: dict | None, creds) -> None:
    try:
        if source == "account" and account:
            import database as db
            with db.get_conn() as conn:
                conn.execute("UPDATE social_accounts SET access_token=%s WHERE id=%s",
                             (creds.token, account["id"]))
        elif source == "file":
            _token_file().write_text(json.dumps({"token": creds.token,
                                                 "refresh_token": creds.refresh_token}))
    except Exception as e:
        print(f"[youtube] Could not save refreshed token: {e}")


def _resolve_credentials(user_id: int | None = None):
    """Find YouTube credentials, in order:
    1. the user's channel connected on the Accounts page (social_accounts table)
    2. YOUTUBE_REFRESH_TOKEN env var (owner channel for CLI/automation)
    3. youtube_token.json on the persistent data disk (or legacy repo location)
    Returns (credentials, source, account) or raises YouTubeNotConnected.
    """
    uid = user_id if user_id is not None else getattr(_ctx, "user_id", None)
    if uid:
        account = _account_for_user(uid)
        if account:
            return _make_creds(account.get("access_token"), account.get("refresh_token")), "account", account
        raise YouTubeNotConnected(
            "YouTube is not connected for this account. Go to Accounts → Connect YouTube, then try again.")

    env_refresh = os.getenv("YOUTUBE_REFRESH_TOKEN", "")
    if env_refresh:
        return _make_creds(None, env_refresh), "env", None

    for path in (_token_file(), Path(config.YOUTUBE_TOKEN_FILE)):
        if path.exists():
            data = json.loads(path.read_text())
            return _make_creds(data.get("token"), data.get("refresh_token")), "file", None

    # Interactive browser login only makes sense on a developer machine
    if sys.stdin.isatty() and not os.getenv("RENDER"):
        flow = google_auth_oauthlib.flow.InstalledAppFlow.from_client_config(
            {"installed": {
                "client_id": config.YOUTUBE_CLIENT_ID,
                "client_secret": config.YOUTUBE_CLIENT_SECRET,
                "redirect_uris": [config.YOUTUBE_REDIRECT_URI],
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
            }},
            scopes=config.YOUTUBE_SCOPES,
        )
        creds = flow.run_local_server(port=8080)
        _token_file().write_text(json.dumps({"token": creds.token, "refresh_token": creds.refresh_token}))
        return creds, "file", None

    raise YouTubeNotConnected(
        "No YouTube credentials found. Connect YouTube on the Accounts page, "
        "or set YOUTUBE_REFRESH_TOKEN for owner/automation uploads.")


def _get_authenticated_service(user_id: int | None = None):
    """Authenticate and return a YouTube API service object (never opens a browser on a server)."""
    if not config.YOUTUBE_CLIENT_ID or not config.YOUTUBE_CLIENT_SECRET:
        raise YouTubeNotConnected("YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET are not set.")
    creds, source, account = _resolve_credentials(user_id)
    if not creds.valid:
        if not creds.refresh_token:
            raise YouTubeNotConnected(
                "YouTube access expired and no refresh token is stored. Reconnect YouTube on the Accounts page.")
        try:
            creds.refresh(google.auth.transport.requests.Request())
        except google.auth.exceptions.RefreshError as e:
            raise YouTubeNotConnected(
                f"YouTube login was revoked or expired ({e}). Reconnect YouTube on the Accounts page.") from e
        _save_refreshed(source, account, creds)
    return googleapiclient.discovery.build("youtube", "v3", credentials=creds, cache_discovery=False)


def get_channel_info() -> dict:
    """Return info about the authenticated channel."""
    youtube = _get_authenticated_service()
    resp = youtube.channels().list(part="snippet,statistics", mine=True).execute()
    items = resp.get("items", [])
    if not items:
        return {}
    ch = items[0]
    channel_id = ch["id"]
    return {
        "channel_id": channel_id,
        "title": ch["snippet"]["title"],
        "description": ch["snippet"].get("description", ""),
        "thumbnail": ch["snippet"].get("thumbnails", {}).get("default", {}).get("url", ""),
        "url": f"https://www.youtube.com/channel/{channel_id}",
        "subscribers": ch.get("statistics", {}).get("subscriberCount", "0"),
        "video_count": ch.get("statistics", {}).get("videoCount", "0"),
        "verified": channel_id == config.YOUTUBE_CHANNEL_ID if config.YOUTUBE_CHANNEL_ID else True,
    }


def upload_video(
    video_path: Path,
    title: str,
    description: str,
    tags: list[str],
    thumbnail_path: Path | None = None,
    privacy: str = "private",
    is_short: bool = False,
    category_id: str = "22",  # People & Blogs
    notify_subscribers: bool = False,
    contains_synthetic_media: bool | None = None,
    publish_at: str | None = None,
    service=None,
    user_id: int | None = None,
) -> dict:
    """Upload a video to YouTube. Returns the video metadata dict.

    contains_synthetic_media: set True for realistic AI-generated presenters/voices
    (YouTube's altered-or-synthetic-content disclosure).
    publish_at: RFC3339 time to auto-publish (requires privacy="private").
    service: an authenticated YouTube client (e.g. from a channel connected in the
    dashboard); otherwise the channel user_id connected on the Accounts page
    (or the job thread's user), then YOUTUBE_REFRESH_TOKEN / token file.
    """
    youtube = service or _get_authenticated_service(user_id)

    body = {
        "snippet": {
            "title": title[:100],
            "description": description + ("\n\n#Shorts" if is_short else ""),
            "tags": tags[:500],
            "categoryId": category_id,
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
            "notifySubscribers": notify_subscribers,
        },
    }
    if contains_synthetic_media is not None:
        body["status"]["containsSyntheticMedia"] = bool(contains_synthetic_media)
    if publish_at:
        body["status"]["privacyStatus"] = "private"
        body["status"]["publishAt"] = publish_at

    media = googleapiclient.http.MediaFileUpload(
        str(video_path),
        mimetype="video/mp4",
        resumable=True,
        chunksize=5 * 1024 * 1024,
    )

    request = youtube.videos().insert(
        part=",".join(body.keys()),
        body=body,
        media_body=media,
    )

    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            print(f"[youtube] Upload {int(status.progress() * 100)}%")

    video_id = response["id"]
    channel_id = config.YOUTUBE_CHANNEL_ID or "your-channel"
    print(f"[youtube] Uploaded: https://youtube.com/watch?v={video_id}")

    if thumbnail_path and Path(thumbnail_path).exists():
        try:
            youtube.thumbnails().set(
                videoId=video_id,
                media_body=googleapiclient.http.MediaFileUpload(str(thumbnail_path)),
            ).execute()
            print(f"[youtube] Thumbnail set for {video_id}")
        except Exception as e:
            print(f"[youtube] Thumbnail upload failed: {e}")

    # Videos from Google Cloud projects that haven't passed YouTube's API audit
    # are forced to private no matter what privacyStatus we send.
    try:
        actual = youtube.videos().list(part="status", id=video_id).execute()
        actual_privacy = actual["items"][0]["status"]["privacyStatus"]
    except Exception:
        actual_privacy = privacy
    warning = None
    if privacy != "private" and not publish_at and actual_privacy == "private":
        warning = ("YouTube set this video to PRIVATE. Uploads from a Google Cloud project that "
                   "hasn't passed the YouTube API Services audit are locked to private. "
                   "Request the audit in Google Cloud Console, or change visibility in YouTube Studio.")
        print(f"[youtube] WARNING: {warning}")

    return {
        "platform": "youtube",
        "video_id": video_id,
        "url": f"https://youtube.com/watch?v={video_id}",
        "channel_url": f"https://www.youtube.com/channel/{channel_id}",
        "short_url": f"https://youtube.com/shorts/{video_id}" if is_short else None,
        "privacy": actual_privacy,
        "requested_privacy": privacy,
        "warning": warning,
    }
