# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/charts.py
# Created:  2026-12-01 05:00 UTC
# Updated:  2026-12-01 10:00 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Branded matplotlib charts: price history, dividends, scoreboard
#           (portfolios vs benchmarks), allocation, and metric cards.
# ──────────────────────────────────────────────────────────────────────────────
from __future__ import annotations

from pathlib import Path
from typing import Optional

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402
from matplotlib.ticker import FuncFormatter  # noqa: E402

from iff import config  # noqa: E402

B = config.BRAND


def _style(fig, ax, title: str, subtitle: str = "") -> None:
    fig.patch.set_facecolor(B["bg"])
    ax.set_facecolor(B["bg"])
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(B["muted"])
    ax.tick_params(colors=B["muted"], labelsize=13)
    ax.grid(axis="y", color=B["panel"], linewidth=1)
    ax.set_axisbelow(True)
    fig.text(0.04, 0.93, title, color=B["text"], fontsize=24, fontweight="bold")
    if subtitle:
        fig.text(0.04, 0.875, subtitle, color=B["muted"], fontsize=14)


def _save(fig, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=100, facecolor=fig.get_facecolor())
    plt.close(fig)
    return path


def price_chart(series: pd.Series, ticker: str, path: Path, buy_price: Optional[float] = None,
                label: str = "1-year price") -> Path:
    fig, ax = plt.subplots(figsize=(12, 6.75))
    fig.subplots_adjust(left=0.08, right=0.97, top=0.82, bottom=0.1)
    up = series.iloc[-1] >= series.iloc[0]
    color = B["up"] if up else B["down"]
    ax.plot(series.index, series.values, color=color, linewidth=3)
    ax.fill_between(series.index, series.values, series.min() * 0.98, color=color, alpha=0.12)
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"${v:,.0f}" if v >= 10 else f"${v:,.2f}"))
    if buy_price:
        ax.axhline(buy_price, color=B["gold"], linestyle="--", linewidth=2)
        ax.annotate(f"Our buy ${buy_price:,.2f}", xy=(series.index[-1], buy_price),
                    xytext=(-10, 10), textcoords="offset points", ha="right",
                    color=B["gold"], fontsize=14, fontweight="bold")
    chg = series.iloc[-1] / series.iloc[0] - 1
    _style(fig, ax, f"{ticker} — {label}", f"{chg * 100:+.1f}% over the period · price only")
    return _save(fig, path)


def dividend_chart(divs: pd.Series, ticker: str, path: Path) -> Optional[Path]:
    if divs is None or divs.empty:
        return None
    yearly = divs.groupby(divs.index.year).sum()
    cur_year = pd.Timestamp.now().year
    yearly = yearly[yearly.index < cur_year].tail(10)
    if len(yearly) < 2:
        return None
    fig, ax = plt.subplots(figsize=(12, 6.75))
    fig.subplots_adjust(left=0.08, right=0.97, top=0.82, bottom=0.1)
    bars = ax.bar(yearly.index.astype(str), yearly.values, color=B["gold"], width=0.6)
    for b, v in zip(bars, yearly.values):
        ax.text(b.get_x() + b.get_width() / 2, v, f"${v:.2f}", ha="center", va="bottom",
                color=B["text"], fontsize=12)
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"${v:,.2f}"))
    _style(fig, ax, f"{ticker} — dividends per share by year", "Full calendar years")
    return _save(fig, path)


def scoreboard_chart(board: list[dict], path: Path, histories: dict | None = None) -> Path:
    """Returns since launch: each portfolio vs its blended benchmark."""
    fig, ax = plt.subplots(figsize=(12, 6.75))
    fig.subplots_adjust(left=0.08, right=0.97, top=0.82, bottom=0.14)
    use_lines = histories and all(len(h) >= 5 for h in histories.values())
    if use_lines:
        for b in board:
            h = histories[b["key"]]
            x = pd.to_datetime([r["nav_date"] for r in h])
            ax.plot(x, [r["nav"] for r in h], color=b["color"], linewidth=3, label=b["short"])
        h0 = next(iter(histories.values()))
        x = pd.to_datetime([r["nav_date"] for r in h0])
        for key, col, lab in (("spy_nav", config.BENCHMARKS["SPY"]["color"], "S&P 500"),
                              ("agg_nav", config.BENCHMARKS["AGG"]["color"], "Bonds")):
            ys = [r[key] for r in h0]
            if all(v is not None for v in ys):
                ax.plot(x, ys, color=col, linewidth=2, linestyle="--", label=lab)
        ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"${v / 1000:,.1f}k"))
        ax.legend(facecolor=B["bg2"], edgecolor=B["panel"], labelcolor=B["text"], fontsize=12,
                  loc="upper left")
    else:
        names, vals, cols = [], [], []
        for b in board:
            names += [b["short"], "benchmark"]
            vals += [b["return"] * 100, (b["benchmark_return"] or 0) * 100]
            cols += [b["color"], B["muted"]]
        xs = []
        x = 0.0
        for i in range(len(board)):
            xs += [x, x + 0.8]
            x += 2.4
        bars = ax.bar(xs, vals, color=cols, width=0.75)
        for bx, v in zip(bars, vals):
            ax.text(bx.get_x() + bx.get_width() / 2, v, f"{v:+.2f}%", ha="center",
                    va="bottom" if v >= 0 else "top", color=B["text"], fontsize=12)
        ax.set_xticks([xs[i * 2] + 0.4 for i in range(len(board))])
        ax.set_xticklabels([b["short"] for b in board], color=B["text"], fontsize=13)
        ax.axhline(0, color=B["muted"], linewidth=1)
        ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:+.1f}%"))
    sub = "Each portfolio vs. its S&P 500 / bond blend · since Dec 1, 2026"
    _style(fig, ax, "The Scoreboard", sub)
    return _save(fig, path)


def allocation_chart(holdings: list[dict], cash: float, portfolio_name: str, color: str,
                     path: Path) -> Path:
    fig, ax = plt.subplots(figsize=(12, 6.75))
    fig.subplots_adjust(left=0.02, right=0.98, top=0.82, bottom=0.04)
    fig.patch.set_facecolor(B["bg"])
    ax.set_facecolor(B["bg"])
    by_sector: dict[str, float] = {}
    for h in holdings:
        k = h.get("sector") or h["asset_type"].upper()
        if h["asset_type"] in ("option", "forex", "commodity", "bond"):
            k = {"option": "Options", "forex": "Currencies", "commodity": "Commodities",
                 "bond": "High-yield bonds"}[h["asset_type"]]
        if h.get("side") == "short":
            k = "Short positions"
        val = h.get("exposure", abs(h["market_value"]))     # gross exposure, never negative
        by_sector[k] = by_sector.get(k, 0) + abs(val)
    by_sector["Cash"] = max(cash, 0)
    items = sorted(by_sector.items(), key=lambda kv: -kv[1])
    total = sum(v for _, v in items) or 1
    palette = [color, B["gold"], "#4FC3F7", "#9575CD", "#F06292", "#81C784", "#FFB74D",
               "#90A4AE", "#E57373", "#64B5F6"]
    cols = [B["panel"] if k == "Cash" else palette[i % len(palette)] for i, (k, _) in enumerate(items)]
    ax.pie([v for _, v in items], colors=cols, startangle=90, counterclock=False,
           wedgeprops={"width": 0.35, "edgecolor": B["bg"], "linewidth": 2},
           center=(-0.6, 0), radius=1.0)
    ax.text(-0.6, 0, f"{len(holdings)}\nposition{'s' if len(holdings) != 1 else ''}", ha="center", va="center", color=B["text"],
            fontsize=20, fontweight="bold")
    for i, (k, v) in enumerate(items[:10]):
        y = 0.85 - i * 0.18
        ax.add_patch(plt.Rectangle((0.75, y - 0.05), 0.1, 0.1, color=cols[i]))
        ax.text(0.92, y, f"{k}  {v / total * 100:.1f}%", color=B["text"], fontsize=15, va="center")
    ax.set_xlim(-1.7, 2.6)
    ax.set_ylim(-1.15, 1.15)
    ax.set_aspect("equal")
    ax.axis("off")
    fig.text(0.04, 0.93, f"{portfolio_name} — allocation", color=B["text"], fontsize=24,
             fontweight="bold")
    fig.text(0.04, 0.885, "Gross exposure (shorts and leveraged positions at full size)",
             color=B["muted"], fontsize=13)
    return _save(fig, path)
