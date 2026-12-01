# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/slides.py
# Created:  2026-12-01 05:10 UTC
# Updated:  2026-12-01 09:30 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Branded slide composer (16:9 long-form, 9:16 Shorts) and the
#           1280×720 thumbnail. One consistent look = channel identity.
# ──────────────────────────────────────────────────────────────────────────────
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

from iff import config
from iff.presenter import _hex, font_path, portrait

B = config.BRAND


def F(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(font_path(bold), size)


def _gradient(w: int, h: int) -> Image.Image:
    top, bot = _hex(B["bg"]), _hex(B["bg2"])
    img = Image.new("RGB", (w, h), top)
    d = ImageDraw.Draw(img)
    for y in range(h):
        t = y / h
        d.line([(0, y), (w, y)], fill=tuple(int(top[i] + (bot[i] - top[i]) * t) for i in range(3)))
    return img


def wrap(text: str, font: ImageFont.FreeTypeFont, max_w: int) -> list[str]:
    lines, cur = [], ""
    for word in text.split():
        trial = f"{cur} {word}".strip()
        if font.getlength(trial) <= max_w:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def _fit_text(d: ImageDraw.ImageDraw, text: str, box: tuple[int, int, int, int], max_size: int,
              min_size: int = 22, bold: bool = True, fill=None, spacing: float = 1.2,
              align: str = "left") -> None:
    x0, y0, x1, y1 = box
    size = max_size
    while size >= min_size:
        f = F(size, bold)
        lines = wrap(text, f, x1 - x0)
        if len(lines) * size * spacing <= (y1 - y0):
            break
        size -= 2
    f = F(size, bold)
    lines = wrap(text, f, x1 - x0)
    y = y0
    for ln in lines:
        x = x0 if align == "left" else x0 + ((x1 - x0) - f.getlength(ln)) / 2
        d.text((x, y), ln, font=f, fill=fill or _hex(B["text"]))
        y += int(size * spacing)


def _pill(d: ImageDraw.ImageDraw, xy: tuple[int, int], text: str, color: str, size: int = 28,
          text_color: str = "#0B1F3A") -> int:
    f = F(size, True)
    w = int(f.getlength(text)) + size
    x, y = xy
    d.rounded_rectangle((x, y, x + w, y + int(size * 1.6)), radius=int(size * 0.8),
                        fill=_hex(color))
    d.text((x + size // 2, y + int(size * 0.25)), text, font=f, fill=_hex(text_color))
    return w


def _paste_chart(canvas: Image.Image, chart: Path, box: tuple[int, int, int, int]) -> None:
    img = Image.open(chart).convert("RGB")
    x0, y0, x1, y1 = box
    img.thumbnail((x1 - x0, y1 - y0), Image.LANCZOS)
    canvas.paste(img, (x0 + ((x1 - x0) - img.width) // 2, y0 + ((y1 - y0) - img.height) // 2))


def _disclaimer_strip(img: Image.Image, d: ImageDraw.ImageDraw, y: int, size: int) -> None:
    """Educational disclaimer on every frame of every video."""
    W = img.width
    d.rectangle((0, y, W, y + int(size * 1.9)), fill=_hex("#000000"))
    f = F(size, True)
    txt = config.DISCLAIMER_ONSCREEN
    while f.getlength(txt) > W - 40 and size > 14:
        size -= 1
        f = F(size, True)
    d.text(((W - f.getlength(txt)) / 2, y + int(size * 0.45)), txt, font=f,
           fill=_hex(B["gold"]))


def _disclaimer_card(img: Image.Image, d: ImageDraw.ImageDraw,
                     box: tuple[int, int, int, int]) -> None:
    """Full disclaimer card shown on the opening slide."""
    x0, y0, x1, y1 = box
    d.rounded_rectangle(box, radius=20, fill=_hex("#000000"), outline=_hex(B["gold"]), width=3)
    d.text((x0 + 30, y0 + 22), "FOR EDUCATIONAL PURPOSES ONLY", font=F(38, True),
           fill=_hex(B["gold"]))
    _fit_text(d, config.CHANNEL_MISSION + " These are model portfolios — not financial "
              "advice and not a recommendation to buy or sell any security.",
              (x0 + 30, y0 + 80, x1 - 30, y1 - 20), max_size=30, min_size=18, bold=False)


def long_slide(out: Path, *, heading: str, ticker: str, name: str, price: str,
               portfolio_short: str, portfolio_color: str, bullets: list[str],
               chart: Optional[Path] = None, hero_text: Optional[str] = None,
               episode_label: str = "", disclaimer_card: bool = False) -> Path:
    W, H = 1920, 1080
    img = _gradient(W, H)
    d = ImageDraw.Draw(img)
    # header
    d.rectangle((0, 0, W, 108), fill=_hex(B["bg"]))
    d.line((0, 108, W, 108), fill=_hex(B["gold"]), width=4)
    d.text((60, 30), config.CHANNEL_NAME.upper(), font=F(40, True), fill=_hex(B["gold"]))
    hf = F(40, True)
    d.text((W - 60 - hf.getlength(heading.upper()), 30), heading.upper(), font=hf,
           fill=_hex(B["text"]))
    # main panel
    main = (60, 150, 1260, 825)
    d.rounded_rectangle((main[0] - 10, main[1] - 10, main[2] + 10, main[3] + 10), radius=24,
                        fill=_hex(B["bg"]))
    if chart and Path(chart).exists():
        _paste_chart(img, chart, main)
    else:
        _fit_text(d, hero_text or name, (main[0] + 60, main[1] + 80, main[2] - 60, main[3] - 60),
                  max_size=96, align="left")
    # presenter column
    por = portrait(330)
    img.paste(por, (1420, 150), por)
    d.text((1585 - F(34, True).getlength(config.PRESENTER["name"]) / 2, 500),
           config.PRESENTER["name"], font=F(34, True), fill=_hex(B["text"]))
    t = config.PRESENTER["title"]
    d.text((1585 - F(24).getlength(t) / 2, 545), t, font=F(24), fill=_hex(B["muted"]))
    y = 610
    for b in bullets[:4]:
        lines = wrap(b, F(30, True), 500)
        d.ellipse((1320, y + 12, 1336, y + 28), fill=_hex(portfolio_color))
        for ln in lines[:2]:
            d.text((1352, y), ln, font=F(30, True), fill=_hex(B["text"]))
            y += 40
        y += 14
        if y > 820:
            break
    # lower third
    d.rounded_rectangle((60, 880, W - 60, 1030), radius=28, fill=_hex(B["panel"]))
    d.text((100, 905), ticker, font=F(64, True), fill=_hex(B["text"]))
    tx = 100 + int(F(64, True).getlength(ticker)) + 40
    d.text((tx, 912), name[:48], font=F(34, True), fill=_hex(B["text"]))
    d.text((tx, 960), price, font=F(30), fill=_hex(B["muted"]))
    pw = int(F(30, True).getlength(portfolio_short)) + 30
    _pill(d, (W - 100 - pw, 925), portfolio_short, portfolio_color, 30)
    if episode_label:
        d.text((W - 100 - F(22).getlength(episode_label), 985), episode_label, font=F(22),
               fill=_hex(B["muted"]))
    if disclaimer_card:
        _disclaimer_card(img, d, (100, 560, 1220, 810))
    _disclaimer_strip(img, d, 1040, 20)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    return out


def short_slide(out: Path, *, caption: str, ticker: str, portfolio_short: str,
                portfolio_color: str, chart: Optional[Path] = None, kicker: str = "") -> Path:
    W, H = 1080, 1920
    img = _gradient(W, H)
    d = ImageDraw.Draw(img)
    d.text((60, 80), config.CHANNEL_NAME.upper(), font=F(40, True), fill=_hex(B["gold"]))
    _pill(d, (60, 160), portfolio_short, portfolio_color, 34)
    d.text((60, 250), ticker, font=F(120, True), fill=_hex(B["text"]))
    if kicker:
        d.text((60, 400), kicker[:40], font=F(40), fill=_hex(B["muted"]))
    if chart and Path(chart).exists():
        _paste_chart(img, chart, (40, 480, W - 40, 1090))
    # caption block
    d.rounded_rectangle((40, 1130, W - 40, 1580), radius=30, fill=_hex(B["bg"]))
    _fit_text(d, caption, (80, 1160, W - 80, 1560), max_size=64, min_size=36, align="center")
    por = portrait(220)
    img.paste(por, (60, 1640), por)
    d.text((310, 1680), config.PRESENTER["name"], font=F(44, True), fill=_hex(B["text"]))
    d.text((310, 1740), "Full breakdown on the channel", font=F(32), fill=_hex(B["muted"]))
    _disclaimer_strip(img, d, 1868, 22)
    d.rectangle((0, 0, W, 54), fill=_hex("#000000"))
    f = F(26, True)
    top = "EDUCATIONAL PURPOSES ONLY · NOT ADVICE"
    d.text(((W - f.getlength(top)) / 2, 12), top, font=f, fill=_hex(B["gold"]))
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    return out


def thumbnail(out: Path, *, headline: str, subtext: str, ticker: str, portfolio_short: str,
              portfolio_color: str, change_text: str = "") -> Path:
    W, H = 1280, 720
    img = _gradient(W, H)
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, 22, H), fill=_hex(portfolio_color))
    _pill(d, (60, 50), portfolio_short + " PORTFOLIO", portfolio_color, 30)
    d.text((60, 120), ticker, font=F(170, True), fill=_hex(B["text"]))
    _fit_text(d, headline.upper(), (60, 330, 820, 560), max_size=96, min_size=48,
              fill=_hex(B["gold"]), spacing=1.05)
    d.text((60, 600), subtext.upper()[:30], font=F(44, True), fill=_hex(B["text"]))
    por = portrait(430)
    img.paste(por, (820, 150), por)
    if change_text:
        _pill(d, (870, 600), change_text, B["up"] if not change_text.startswith("-") else
              B["down"], 40, text_color="#FFFFFF")
    out.parent.mkdir(parents=True, exist_ok=True)
    img.convert("RGB").save(out, quality=92)
    return out
