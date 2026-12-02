# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/presenter.py
# Created:  2026-12-01 05:05 UTC
# Updated:  2026-12-02 01:50 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  The AI presenter (Avery Stone): portrait card, voice (edge-tts with
#           sentence timings for captions), optional HeyGen lip-sync avatar.
# ──────────────────────────────────────────────────────────────────────────────
"""Presenter assets and voice.

Backends
* card   (default) — branded portrait card on every slide + TTS voice. Free.
* heygen — lip-synced talking avatar from HeyGen (needs HEYGEN_API_KEY,
           HEYGEN_AVATAR_ID, HEYGEN_VOICE_ID). Composited picture-in-picture.

Drop a portrait at iff/assets/presenter.png (square, ≥ 800px) to replace the
generated placeholder. Generate it once with any image model using
config.PRESENTER["look"] so the character stays identical every day.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path

import requests
from PIL import Image, ImageDraw

from iff import config

log = logging.getLogger("iff.presenter")
P = config.PRESENTER
B = config.BRAND


def font_path(bold: bool = False) -> str:
    import matplotlib
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    return str(Path(matplotlib.get_data_path()) / "fonts" / "ttf" / name)


def _hex(c: str) -> tuple[int, int, int]:
    c = c.lstrip("#")
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def portrait(size: int = 400) -> Image.Image:
    """Circular presenter portrait (user-supplied or generated placeholder)."""
    custom = config.ASSETS_DIR / "presenter.png"
    if custom.exists():
        img = Image.open(custom).convert("RGBA")
        w, h = img.size
        s = min(w, h)
        img = img.crop(((w - s) // 2, 0, (w - s) // 2 + s, s)).resize((size, size), Image.LANCZOS)
    else:
        img = Image.new("RGBA", (size, size), _hex(B["bg2"]) + (255,))
        d = ImageDraw.Draw(img)
        # stylized silhouette: shoulders (blazer), shirt collar, head, gold sapling pin
        d.ellipse((size * 0.12, size * 0.62, size * 0.88, size * 1.25), fill=_hex("#1B2A44"))
        d.polygon([(size * 0.42, size * 0.64), (size * 0.5, size * 0.80),
                   (size * 0.58, size * 0.64)], fill=(245, 247, 250))
        d.ellipse((size * 0.33, size * 0.22, size * 0.67, size * 0.60), fill=_hex("#C99A7A"))
        d.chord((size * 0.31, size * 0.17, size * 0.69, size * 0.48), 180, 360,
                fill=_hex("#3B2A20"))
        d.ellipse((size * 0.66, size * 0.74, size * 0.71, size * 0.79), fill=_hex(B["gold"]))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    ring = ImageDraw.Draw(out)
    ring.ellipse((2, 2, size - 3, size - 3), outline=_hex(B["gold"]), width=max(4, size // 60))
    return out


# ── Voice ─────────────────────────────────────────────────────────────────────
def _net_kwargs() -> dict:
    """Honor HTTPS_PROXY and SSL_CERT_FILE (corporate/sandbox proxies)."""
    import ssl

    import aiohttp
    kw: dict = {}
    proxy = os.getenv("HTTPS_PROXY") or os.getenv("https_proxy")
    if proxy:
        kw["proxy"] = proxy
    ca = os.getenv("SSL_CERT_FILE")
    if ca and Path(ca).exists():
        kw["connector"] = aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=ca))
    return kw


async def _edge_tts(text: str, mp3: Path, voice: str, rate: str) -> list[tuple[float, float, str]]:
    import edge_tts
    comm = edge_tts.Communicate(text, voice, rate=rate, boundary="SentenceBoundary",
                                **_net_kwargs())
    cues: list[tuple[float, float, str]] = []
    audio = bytearray()
    async for chunk in comm.stream():
        if chunk["type"] == "audio":
            audio.extend(chunk["data"])
        elif chunk["type"] in ("SentenceBoundary", "WordBoundary"):
            start = chunk["offset"] / 1e7
            cues.append((start, start + chunk["duration"] / 1e7, chunk["text"]))
    mp3.write_bytes(bytes(audio))
    return cues


def speak(text: str, mp3: Path, voice: str | None = None, rate: str | None = None
          ) -> list[tuple[float, float, str]]:
    """Synthesize narration to MP3. Returns caption cues (start, end, text) in seconds."""
    mp3.parent.mkdir(parents=True, exist_ok=True)
    voice = voice or P["voice"]
    rate = rate or P["voice_rate"]
    last_err = None
    for attempt in range(3):
        try:
            cues = asyncio.run(_edge_tts(text, mp3, voice, rate))
            if mp3.exists() and mp3.stat().st_size > 1000:
                return cues
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(2 * (attempt + 1))
    # Offline fallback: espeak-ng (installed in the Docker image) → MP3 via ffmpeg
    try:
        _espeak(text, mp3)
    except Exception as e:
        raise RuntimeError(f"TTS failed for {mp3.name}: {last_err or e}") from e
    if not mp3.exists() or mp3.stat().st_size < 1000:
        raise RuntimeError(f"TTS produced no audio for {mp3.name} (edge-tts error: {last_err})")
    return []


def _espeak(text: str, mp3: Path) -> None:
    import shutil
    import subprocess
    import tempfile

    from iff.video import ffmpeg_bin
    exe = shutil.which("espeak-ng") or shutil.which("espeak")
    if not exe:
        raise RuntimeError("espeak-ng is not installed")
    mp3.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "speech.wav"
        subprocess.run([exe, "-v", "en-us", "-s", "160", "-w", str(wav), text], check=True,
                       capture_output=True, timeout=600)
        subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(wav),
                        "-codec:a", "libmp3lame", "-b:a", "128k", str(mp3)], check=True,
                       capture_output=True, timeout=600)


# ── Optional: HeyGen lip-synced avatar ────────────────────────────────────────
def heygen_enabled() -> bool:
    return (P["avatar_backend"] == "heygen" and bool(os.getenv("HEYGEN_API_KEY"))
            and bool(P["heygen_avatar_id"]) and bool(P["heygen_voice_id"]))


def heygen_render(text: str, out_mp4: Path, aspect: str = "16:9", timeout: int = 1800) -> Path:
    """Render a talking-avatar clip with HeyGen's v2 API (text → avatar video)."""
    key = os.environ["HEYGEN_API_KEY"]
    dims = {"16:9": {"width": 1280, "height": 720}, "9:16": {"width": 720, "height": 1280}}[aspect]
    body = {
        "video_inputs": [{
            "character": {"type": "avatar", "avatar_id": P["heygen_avatar_id"],
                          "avatar_style": "normal"},
            "voice": {"type": "text", "input_text": text, "voice_id": P["heygen_voice_id"]},
            "background": {"type": "color", "value": B["bg"]},
        }],
        "dimension": dims,
    }
    r = requests.post("https://api.heygen.com/v2/video/generate", json=body,
                      headers={"X-Api-Key": key}, timeout=60)
    r.raise_for_status()
    vid = r.json()["data"]["video_id"]
    t0 = time.time()
    while time.time() - t0 < timeout:
        s = requests.get("https://api.heygen.com/v1/video_status.get", params={"video_id": vid},
                         headers={"X-Api-Key": key}, timeout=30)
        s.raise_for_status()
        data = s.json()["data"]
        if data["status"] == "completed":
            out_mp4.parent.mkdir(parents=True, exist_ok=True)
            with requests.get(data["video_url"], stream=True, timeout=300) as dl:
                dl.raise_for_status()
                with open(out_mp4, "wb") as f:
                    f.writelines(dl.iter_content(1 << 20))
            return out_mp4
        if data["status"] == "failed":
            raise RuntimeError(f"HeyGen failed: {data.get('error')}")
        time.sleep(15)
    raise TimeoutError("HeyGen render timed out")
