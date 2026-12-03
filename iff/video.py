# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/video.py
# Created:  2026-12-01 05:15 UTC
# Updated:  2026-12-01 05:15 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Assemble narration + slides into the long-form episode and Shorts
#           with ffmpeg; write SRT captions and chapter timestamps.
# ──────────────────────────────────────────────────────────────────────────────
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import wave
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from iff import presenter

log = logging.getLogger("iff.video")

GAP_SECONDS = 0.6
SAMPLE_RATE = 44100


def ffmpeg_bin() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _run(args: list[str]) -> None:
    res = subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", *args],
                         capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {res.stderr[-1500:]}")


def to_wav(src: Path, dst: Path) -> float:
    _run(["-i", str(src), "-ac", "1", "-ar", str(SAMPLE_RATE), "-sample_fmt", "s16", str(dst)])
    with wave.open(str(dst)) as w:
        return w.getnframes() / w.getframerate()


def concat_wavs(parts: list[Path], dst: Path, gap: float = GAP_SECONDS) -> float:
    silence = b"\x00\x00" * int(SAMPLE_RATE * gap)
    total = 0
    with wave.open(str(dst), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(SAMPLE_RATE)
        for p in parts:
            with wave.open(str(p)) as w:
                frames = w.readframes(w.getnframes())
            out.writeframes(frames + silence)
            total += len(frames) // 2 + len(silence) // 2
    return total / SAMPLE_RATE


def _srt_time(t: float) -> str:
    ms = round(t * 1000)
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _split_sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]


def fallback_cues(text: str, duration: float) -> list[tuple[float, float, str]]:
    sents = _split_sentences(text)
    words = [max(1, len(s.split())) for s in sents]
    total = sum(words) or 1
    t, cues = 0.0, []
    for s, w in zip(sents, words):
        d = duration * w / total
        cues.append((t, t + d, s))
        t += d
    return cues


def _chunk_cue(start: float, end: float, text: str, max_words: int = 14):
    words = text.split()
    if len(words) <= max_words:
        return [(start, end, text)]
    n = (len(words) + max_words - 1) // max_words
    step = (end - start) / n
    return [(start + i * step, start + (i + 1) * step,
             " ".join(words[i * max_words:(i + 1) * max_words])) for i in range(n)]


def write_srt(cues: list[tuple[float, float, str]], path: Path) -> Path:
    lines = []
    i = 1
    for start, end, text in cues:
        for s, e, t in _chunk_cue(start, end, text):
            lines += [str(i), f"{_srt_time(s)} --> {_srt_time(e)}", t, ""]
            i += 1
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


@dataclass
class SegmentAudio:
    key: str
    heading: str
    wav: Path
    duration: float
    cues: list[tuple[float, float, str]] = field(default_factory=list)
    avatar_clip: Path | None = None


def narrate(key: str, heading: str, text: str, work: Path, use_heygen: bool = False,
            aspect: str = "16:9") -> SegmentAudio:
    work.mkdir(parents=True, exist_ok=True)
    wav = work / f"{key}.wav"
    clip = None
    if use_heygen:
        clip = presenter.heygen_render(text, work / f"{key}_avatar.mp4", aspect=aspect)
        dur = to_wav(clip, wav)
        cues = fallback_cues(text, dur)
    else:
        mp3 = work / f"{key}.mp3"
        cues = presenter.speak(text, mp3)
        dur = to_wav(mp3, wav)
        if not cues:
            cues = fallback_cues(text, dur)
    return SegmentAudio(key, heading, wav, dur, cues, clip)


def _music_bed() -> Path | None:
    p = os.getenv("IFF_MUSIC_BED", "")
    return Path(p) if p and Path(p).exists() else None


def encode(images: list[tuple[Path, float]], audio_wav: Path, out: Path,
           size: tuple[int, int]) -> Path:
    """Images with durations + audio → H.264/AAC MP4."""
    lst = out.with_suffix(".images.txt")
    body = ["ffconcat version 1.0"]
    for img, dur in images:
        body += [f"file '{img.resolve()}'", f"duration {max(dur, 0.05):.3f}"]
    body.append(f"file '{images[-1][0].resolve()}'")   # concat demuxer needs a trailing file
    lst.write_text("\n".join(body))
    w, h = size
    args = ["-f", "concat", "-safe", "0", "-i", str(lst), "-i", str(audio_wav)]
    music = _music_bed()
    if music:
        args += ["-stream_loop", "-1", "-i", str(music), "-filter_complex",
                 "[2:a]volume=0.06[m];[1:a][m]amix=inputs=2:duration=first:dropout_transition=0[a]",
                 "-map", "0:v", "-map", "[a]"]
    else:
        args += ["-map", "0:v", "-map", "1:a"]
    args += ["-vf", f"scale={w}:{h},fps=30,format=yuv420p", "-c:v", "libx264", "-preset",
             "veryfast", "-tune", "stillimage", "-crf", "20", "-c:a", "aac", "-b:a", "192k",
             "-shortest", "-movflags", "+faststart", str(out)]
    _run(args)
    lst.unlink(missing_ok=True)
    return out


def overlay_avatar(base: Path, clips: list[Path], out: Path) -> Path:
    """Picture-in-picture the HeyGen clips over the presenter column."""
    lst = out.with_suffix(".clips.txt")
    lst.write_text("\n".join(f"file '{c.resolve()}'" for c in clips))
    joined = out.with_name(out.stem + "_avatar.mp4")
    _run(["-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(joined)])
    _run(["-i", str(base), "-i", str(joined), "-filter_complex",
          "[1:v]scale=520:-2[a];[0:v][a]overlay=W-w-60:140:shortest=1",
          "-map", "0:a", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "copy",
          str(out)])
    return out


def render_long(segments: list[SegmentAudio],
                slide_fn: Callable[[SegmentAudio, int, int, Path], Path],
                bullets_per_segment: dict[str, int], work: Path, out: Path,
                srt_path: Path) -> dict:
    """slide_fn(segment, reveal_count, index, out_png) → slide path."""
    images: list[tuple[Path, float]] = []
    all_cues: list[tuple[float, float, str]] = []
    chapters: list[tuple[float, str]] = []
    t = 0.0
    for si, seg in enumerate(segments):
        chapters.append((t, seg.heading))
        n = max(1, bullets_per_segment.get(seg.key, 1))
        seg_len = seg.duration + GAP_SECONDS
        for k in range(n):
            png = work / f"slide_{si:02d}_{k}.png"
            slide_fn(seg, k + 1, si, png)
            images.append((png, seg_len / n))
        all_cues += [(t + s, t + e, txt) for s, e, txt in seg.cues]
        t += seg_len
    wav = work / "narration.wav"
    total = concat_wavs([s.wav for s in segments], wav)
    base = out if not any(s.avatar_clip for s in segments) else out.with_name(out.stem + "_base.mp4")
    encode(images, wav, base, (1920, 1080))
    if base != out:
        overlay_avatar(base, [s.avatar_clip for s in segments if s.avatar_clip], out)
    write_srt(all_cues, srt_path)
    return {"duration": total, "chapters": chapters}


def render_short(seg: SegmentAudio, slide_fn: Callable[[str, int, Path], Path], work: Path,
                 out: Path, srt_path: Path) -> dict:
    """One caption slide per sentence; captions are burned into the frames."""
    cues = []
    for s, e, txt in seg.cues:
        cues += _chunk_cue(s, e, txt, max_words=12)
    images = []
    for i, (s, e, txt) in enumerate(cues):
        nxt = cues[i + 1][0] if i + 1 < len(cues) else seg.duration + GAP_SECONDS
        png = work / f"short_{seg.key}_{i:02d}.png"
        slide_fn(txt, i, png)
        images.append((png, max(0.3, nxt - (s if i else 0.0))))
    wav = work / f"{seg.key}_full.wav"
    total = concat_wavs([seg.wav], wav)
    encode(images, wav, out, (1080, 1920))
    write_srt(seg.cues, srt_path)
    return {"duration": total}


def chapters_text(chapters: list[tuple[float, str]]) -> str:
    out = []
    for t, name in chapters:
        m, s = divmod(int(t), 60)
        out.append(f"{m}:{s:02d} {name}")
    return "\n".join(out)
