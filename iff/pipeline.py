# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/pipeline.py
# Created:  2026-12-01 05:25 UTC
# Updated:  2026-12-01 08:20 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  End-to-end daily episode: ticker → data → portfolio decision →
#           trade → script → compliance → charts → voice → video + Shorts +
#           thumbnail → (optional) YouTube upload. Also weekly review & queue.
# ──────────────────────────────────────────────────────────────────────────────
from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from iff import charts, compliance, config, market_data as md, rules, slides, video
from iff.facts import build_fact_sheet, money, pct
from iff.ledger import Ledger
from iff.scriptwriter import VideoScript, full_narration, word_count, write_script

log = logging.getLogger("iff.pipeline")


class PipelineError(RuntimeError):
    pass


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "", s.replace("=X", "")).upper()[:24] or "PICK"


_local = threading.local()


def set_log_sink(sink) -> None:
    """Route progress messages for the current thread (used by the web UI)."""
    _local.sink = sink


def _say(msg: str) -> None:
    print(f"[iff] {msg}", flush=True)
    sink = getattr(_local, "sink", None)
    if sink is not None:
        sink(msg)


def _check_script(script: VideoScript, fs) -> compliance.ComplianceReport:
    allowed_extra = [config.DISCLAIMER_SPOKEN, config.PRESENTER["signature_open"],
                     config.PRESENTER["signature_close"], config.CHANNEL_TAGLINE,
                     " ".join(spec.target_return for spec in config.PORTFOLIOS.values())]
    text = full_narration(script) + "\n" + "\n".join(s.narration for s in script.shorts)
    return compliance.check_text(text, fs.values(), allowed_extra, require_disclaimer=True)


def run_pick(query: str, *, portfolio: Optional[str] = None, amount: Optional[float] = None,
             direction: int = 1, tag: str = "core", thesis: str = "", trade: bool = True,
             render: bool = True, make_shorts: bool = True, publish: bool = False,
             privacy: str = "private", publish_at: Optional[str] = None,
             force_template: bool = False, allow_unverified: bool = False,
             ledger: Optional[Ledger] = None, out_root: Optional[Path] = None,
             decision: Optional[dict] = None, manager: Optional[dict] = None,
             snapshot: Optional[md.Snapshot] = None, leverage: float = 1.0) -> dict:
    """Produce one episode. With `decision` (an Investment Hub decision row), the trade is
    already booked: the episode presents that decision and credits the manager."""
    ts = config.stamp()
    led = ledger or Ledger()
    led.init_portfolios()
    _say("auto-updating portfolios (prices, dividends, interest, benchmarks)…")
    try:
        led.mark()
    except Exception as e:  # noqa: BLE001
        log.warning("mark failed (continuing): %s", e)

    _say(f"fetching market data for {query!r}…")
    snap = snapshot or md.get_any_snapshot(query)
    at = md.asset_type_of(snap)
    fits = rules.score_fit(snap)
    if portfolio:
        chosen = next(f for f in fits if f.key == portfolio)
        if not chosen.eligible:
            raise PipelineError("; ".join(chosen.blockers))
    else:
        chosen = rules.best_portfolio(snap)
    key = chosen.key
    spec = config.PORTFOLIOS[key]
    _say(f"{snap.ticker} → {spec.name} (fit score {chosen.score:.0f}: "
         f"{'; '.join(chosen.reasons) or 'manual'})")

    trade_info = None
    today_iso = datetime.now(timezone.utc).date().isoformat()
    if decision is not None:
        trade = False
        if decision.get("action") in ("buy", "add", "short") and decision.get("amount"):
            from iff.ledger import exposure
            pos = led.find_open(key, snap.ticker)
            nav = led.nav(key)
            trade_info = {"amount": decision["amount"], "quantity": decision["quantity"],
                          "price": decision["price"],
                          "weight": (exposure(pos) / nav) if pos and nav else None,
                          "added_to_existing": decision["action"] == "add",
                          "direction": (pos or {}).get("direction") or 1, "portfolio": key,
                          "leverage": (pos or {}).get("leverage") or 1}
    if trade and any(t["symbol"] == snap.ticker and t["side"] == "buy" and
                     t["trade_date"] == today_iso for t in led.trades(key, 50)):
        _say(f"{snap.ticker} was already bought in {spec.name} today — rendering without a new trade")
        trade = False
        prev = led.find_open(key, snap.ticker)
        if prev:
            from iff.ledger import exposure
            nav = led.nav(key)
            trade_info = {"amount": prev["cost_basis"], "quantity": prev["quantity"],
                          "price": prev["entry_price"],
                          "weight": exposure(prev) / nav if nav else None,
                          "added_to_existing": False, "direction": prev["direction"] or 1,
                          "portfolio": key}
    if trade:
        amt = amount or rules.size_position(led, key, snap, tag=tag, direction=direction,
                                            leverage=leverage)
        if amt <= 0:
            raise PipelineError(f"No room/cash to add {snap.ticker} to {spec.name}")
        res = led.buy(key, symbol=snap.ticker, name=snap.name, price=snap.price, amount=amt,
                      sector=snap.sector, tag=tag, thesis=thesis, direction=direction,
                      leverage=leverage, **md.order_kwargs(snap))
        nav = led.nav(key)
        pos = led.find_open(key, snap.ticker)
        from iff.ledger import exposure
        trade_info = {"amount": res.amount, "quantity": res.quantity, "price": res.price,
                      "weight": exposure(pos) / nav if nav else None,
                      "added_to_existing": res.added_to_existing, "direction": direction,
                      "portfolio": key, "leverage": pos.get("leverage") or 1}
        _say(f"booked: {res.quantity:g} @ {money(res.price)} = {money(res.amount)}")
        # Every trade goes in the Investment Hub decision log, whoever placed it.
        try:
            from iff.hub import Hub
            hub = Hub(led)
            short = direction == -1 and at in ("stock", "etf")
            auto_reasons = (list(chosen.reasons) + ([thesis] if thesis else []) +
                            [spec.objective])[:3]
            did = hub._insert_decision(
                reasons=json.dumps(auto_reasons),
                portfolio=key, symbol=snap.ticker, name=snap.name,
                action="add" if res.added_to_existing else ("short" if short else "buy"),
                status="executed",
                thesis=thesis or ("Studio pick — rules-engine fit: " +
                                  ("; ".join(chosen.reasons) or "manual portfolio choice")),
                quantity=res.quantity, price=res.price, amount=res.amount,
                trade_id=led.last_trade_id(), author_name="Studio (daily pick)",
                author_email="", created_at=datetime.now(timezone.utc).isoformat(
                    timespec="seconds"))
            trade_info["decision_id"] = did
            trade_info["reasons"] = auto_reasons
            with led._conn() as c:
                c.execute("UPDATE positions SET reasons=? WHERE id=?",
                          (json.dumps(auto_reasons), res.position_id))
        except Exception as e:  # noqa: BLE001
            log.warning("could not log decision: %s", e)

    board = led.scoreboard()
    fs = build_fact_sheet(snap, key, trade_info, board, chosen.reasons, led.pick_count(),
                          fx_rates={c: v["rate"] for c, v in led.fx_rates().items()})
    if manager and manager.get("name") and manager["name"] != "Unassigned":
        fs.add("Portfolio manager", f"{manager['name']}, {manager.get('title') or 'Portfolio Manager'}")
    if decision:
        fs.add("Manager's decision", decision["action"].upper())
        for i, r in enumerate(decision.get("reasons") or [], 1):
            fs.add(f"Manager's reason {i}", r)
        fs.add("Manager's thesis", decision.get("thesis", ""))
        if decision.get("conviction"):
            fs.add("Manager's conviction", f"{decision['conviction']} out of 5")
        if decision.get("target_price"):
            fs.add("Manager's price target", money(decision["target_price"]))
        if decision.get("stop_price"):
            fs.add("Manager's stop / exit level", money(decision["stop_price"]))
        if decision.get("horizon"):
            fs.add("Manager's time horizon", decision["horizon"])
    today = datetime.now(timezone.utc).strftime("%A, %B %d, %Y")

    _say("writing script…")
    script, writer = write_script(fs, snap.summary, today, trade_info, board, force_template)
    _apply_reasons(script, (decision or {}).get("reasons") or (trade_info or {}).get("reasons"))
    fixes = compliance.enforce_disclaimers(script)
    report = _check_script(script, fs)
    if not report.ok and writer == "claude":
        _say(f"{report.summary()} — asking for a revision")
        script, writer = write_script(fs, snap.summary, today, trade_info, board,
                                      force_template, feedback=report.summary())
        _apply_reasons(script, (decision or {}).get("reasons") or
                       (trade_info or {}).get("reasons"))
        fixes = compliance.enforce_disclaimers(script)
        report = _check_script(script, fs)
    _say(report.summary())

    job = Path(out_root or config.OUTPUT_DIR) / f"{ts}_{_safe(snap.ticker)}"
    work = job / "work"
    work.mkdir(parents=True, exist_ok=True)
    base = f"{_safe(snap.ticker)}"
    manifest: dict = {
        "_generated": datetime.now(timezone.utc).isoformat(),
        "query": query, "ticker": snap.ticker, "name": snap.name, "asset_type": at,
        "portfolio": key, "fit": {"score": chosen.score, "reasons": chosen.reasons},
        "trade": trade_info, "writer": writer, "compliance": report.summary(),
        "compliance_ok": report.ok, "disclaimer_fixes": fixes,
        "words": word_count(full_narration(script)),
        "job_dir": str(job), "files": {}, "published": {},
    }
    (job / config.stamped(f"{base}_factsheet", "txt")).write_text(fs.as_text())
    (job / config.stamped(f"{base}_snapshot", "json")).write_text(
        json.dumps(snap.to_dict(), indent=2, default=str))
    script_path = job / config.stamped(f"{base}_script", "json")
    script_path.write_text(script.model_dump_json(indent=2))
    manifest["files"]["script"] = str(script_path)

    if render:
        manifest.update(_render(snap, at, spec, key, script, board, led, trade_info, job, work,
                                base, make_shorts))

    desc = (compliance.description_header() + script.description + "\n\nCHAPTERS\n" + manifest.get("chapters_text", "") +
            compliance.description_footer(snap.ticker, spec.name))
    desc_path = job / config.stamped(f"{base}_description", "txt")
    desc_path.write_text(desc)
    manifest["files"]["description"] = str(desc_path)
    manifest["title"] = script.title
    manifest["tags"] = script.tags
    manifest["pinned_comment"] = script.pinned_comment

    if publish and render:
        if not report.ok and not allow_unverified:
            raise PipelineError(f"Refusing to publish: {report.summary()} "
                                "(review the script or pass --allow-unverified)")
        manifest["published"] = _publish(manifest, script, desc, privacy, publish_at)

    try:
        manifest["ledger_export"] = str(led.export())
    except Exception as e:  # noqa: BLE001
        log.warning("ledger export failed: %s", e)
    if trade_info and trade_info.get("decision_id") and render:
        try:
            from iff.hub import Hub
            Hub(led).attach_episode(trade_info["decision_id"], str(job))
        except Exception as e:  # noqa: BLE001
            log.warning("could not link episode to decision: %s", e)
    mpath = job / config.stamped(f"{base}_manifest", "json")
    mpath.write_text(json.dumps(manifest, indent=2, default=str))
    manifest["files"]["manifest"] = str(mpath)
    _say(f"done → {job}")
    return manifest


def _apply_reasons(script: VideoScript, reasons: Optional[list]) -> None:
    """Show the three reasons on screen during 'The Decision'."""
    if not reasons:
        return
    for seg in script.segments:
        if seg.key == "decision":
            seg.on_screen = [str(r)[:60] for r in reasons[:3]]


def _history_symbol(snap: md.Snapshot, at: str) -> str:
    return (snap.extra or {}).get("underlying", snap.ticker) if at == "option" else snap.ticker


def _render(snap, at, spec, key, script: VideoScript, board, led: Ledger, trade_info, job: Path,
            work: Path, base: str, make_shorts: bool) -> dict:
    from iff import presenter
    out: dict = {"files": {}}
    _say("drawing charts…")
    hist_sym = _history_symbol(snap, at)
    price_png = None
    try:
        s1 = md.get_history(hist_sym, "1y")
        price_png = charts.price_chart(
            s1, hist_sym, work / "chart_price.png",
            buy_price=(trade_info["price"] if trade_info and at in ("stock", "etf", "forex")
                       else None),
            label="1-year price" if at != "forex" else "1-year exchange rate")
    except Exception as e:  # noqa: BLE001
        log.warning("price chart failed: %s", e)
    div_png = None
    if at in ("stock", "etf"):
        try:
            div_png = charts.dividend_chart(md.get_dividends(snap.ticker), snap.ticker,
                                            work / "chart_dividends.png")
        except Exception as e:  # noqa: BLE001
            log.warning("dividend chart failed: %s", e)
    hists = {b["key"]: led.nav_history(b["key"]) for b in board}
    board_png = charts.scoreboard_chart(board, work / "chart_scoreboard.png", hists)
    alloc_png = charts.allocation_chart(led.holdings(key), led.portfolio(key)["cash"], spec.name,
                                        spec.color, work / "chart_allocation.png")
    chart_for = {"business": div_png, "numbers": price_png, "bull_bear": None,
                 "decision": alloc_png, "scoreboard": board_png}
    hero = {"cold_open": f"{snap.name}", "bull_bear": "Bull vs. Bear",
            "close": "Plant it today. Harvest it tomorrow."}
    price_txt = f"{money(snap.price, 2 if snap.price >= 1 else 4)} · {snap.as_of[:10]}"
    episode = f"Pick #{led.pick_count()} · {datetime.now(timezone.utc):%b %d, %Y}"

    use_heygen = presenter.heygen_enabled()
    _say(f"recording narration ({'HeyGen avatar' if use_heygen else 'voice: ' + config.PRESENTER['voice']})…")
    seg_audio = [video.narrate(s.key, s.heading, s.narration, work / "audio", use_heygen)
                 for s in script.segments]
    bullets = {s.key: s.on_screen for s in script.segments}

    def slide_fn(seg, reveal, idx, png):
        return slides.long_slide(
            png, heading=seg.heading, ticker=snap.ticker.replace("=X", ""), name=snap.name,
            price=price_txt, portfolio_short=spec.short, portfolio_color=spec.color,
            bullets=bullets.get(seg.key, [])[:reveal], chart=chart_for.get(seg.key),
            hero_text=hero.get(seg.key, script.segments[idx].heading), episode_label=episode,
            disclaimer_card=(idx == 0))

    _say("rendering long-form episode…")
    long_mp4 = job / config.stamped(f"{base}_episode", "mp4")
    srt = job / config.stamped(f"{base}_episode", "srt")
    info = video.render_long(seg_audio, slide_fn, {k: max(1, len(v)) for k, v in bullets.items()},
                             work, long_mp4, srt)
    out["files"]["video"] = str(long_mp4)
    out["files"]["captions"] = str(srt)
    out["duration_seconds"] = round(info["duration"], 1)
    out["chapters_text"] = video.chapters_text(info["chapters"])
    _say(f"episode length {info['duration'] / 60:.1f} min")

    thumb = job / config.stamped(f"{base}_thumbnail", "jpg")
    chg = pct(snap.return_1y, 0, signed=True) + " 1Y" if snap.return_1y is not None else ""
    slides.thumbnail(thumb, headline=script.thumbnail_text, subtext=script.thumbnail_subtext,
                     ticker=snap.ticker.replace("=X", "")[:8], portfolio_short=spec.short,
                     portfolio_color=spec.color, change_text=chg)
    out["files"]["thumbnail"] = str(thumb)

    out["shorts"] = []
    if make_shorts:
        short_charts = [price_png, price_png, board_png]
        for i, sh in enumerate(script.shorts):
            _say(f"rendering Short {i + 1}/{len(script.shorts)}…")
            seg = video.narrate(f"short{i + 1}", sh.title, sh.narration, work / "audio",
                                use_heygen, aspect="9:16")
            chart = short_charts[i % len(short_charts)]

            def sfn(caption, j, png, _chart=chart, _sh=sh):
                return slides.short_slide(png, caption=caption,
                                          ticker=snap.ticker.replace("=X", "")[:8],
                                          portfolio_short=spec.short,
                                          portfolio_color=spec.color, chart=_chart,
                                          kicker=(_sh.on_screen[0] if _sh.on_screen else ""))
            smp4 = job / config.stamped(f"{base}_short{i + 1}", "mp4")
            ssrt = job / config.stamped(f"{base}_short{i + 1}", "srt")
            sinfo = video.render_short(seg, sfn, work, smp4, ssrt)
            out["shorts"].append({"title": sh.title, "video": str(smp4), "captions": str(ssrt),
                                  "duration_seconds": round(sinfo["duration"], 1)})
    return out


def _publish(manifest: dict, script: VideoScript, desc: str, privacy: str,
             publish_at: Optional[str]) -> dict:
    from publishers.youtube_publisher import upload_video
    flags = compliance.youtube_flags()
    res = {}
    _say("uploading episode to YouTube…")
    res["episode"] = upload_video(
        Path(manifest["files"]["video"]), script.title, desc, script.tags,
        thumbnail_path=Path(manifest["files"]["thumbnail"]), privacy=privacy,
        category_id=flags["category_id"], contains_synthetic_media=flags["contains_synthetic_media"],
        publish_at=publish_at)
    res["shorts"] = []
    ep_url = res["episode"].get("url", "")
    for sh in manifest.get("shorts", []):
        sdesc = (compliance.description_header() + f"{sh['title']}\n\nFull episode: {ep_url}"
                 f"\n\n" + config.DISCLAIMER_TEXT)
        res["shorts"].append(upload_video(
            Path(sh["video"]), sh["title"], sdesc, script.tags[:10], privacy=privacy,
            is_short=True, category_id=flags["category_id"],
            contains_synthetic_media=flags["contains_synthetic_media"], publish_at=publish_at))
    return res


# ── Queue: one pick per day from a text file ─────────────────────────────────
def pop_queue(path: Path | None = None) -> Optional[tuple[str, Optional[str]]]:
    """Next queued pick. Line format: `QUERY` or `QUERY | portfolio_key`."""
    path = Path(path or config.QUEUE_FILE)
    if not path.exists():
        return None
    lines = path.read_text().splitlines()
    for i, ln in enumerate(lines):
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        q, _, pk = s.partition("|")
        rest = lines[:i] + lines[i + 1:]
        path.write_text("\n".join(rest) + ("\n" if rest else ""))
        done = path.with_name(path.stem + "_done.txt")
        with open(done, "a") as f:
            f.write(f"{config.stamp()}  {s}\n")
        pk = pk.strip() or None
        if pk:
            try:
                pk = config.portfolio_key(pk)
            except KeyError as e:
                raise PipelineError(f"Unknown portfolio {pk!r} in queue line: {s}") from e
        return q.strip(), pk
    return None


# ── Weekly review episode ─────────────────────────────────────────────────────
def run_weekly(*, publish: bool = False, privacy: str = "private",
               ledger: Optional[Ledger] = None, out_root: Optional[Path] = None) -> dict:
    """Scoreboard + holdings review across all portfolios (no trade)."""
    from iff.scriptwriter import Segment
    led = ledger or Ledger()
    led.init_portfolios()
    led.mark()
    board = led.scoreboard()
    ts = config.stamp()
    job = Path(out_root or config.OUTPUT_DIR) / f"{ts}_WEEKLY"
    work = job / "work"
    work.mkdir(parents=True, exist_ok=True)
    p = config.PRESENTER
    segs = [Segment(key="cold_open", heading="Weekly Scoreboard",
                    narration=f"{p['signature_open']} Remember: everything here is for education. "
                              f"{config.CHANNEL_MISSION} It's the weekly review: every portfolio, "
                              "every position, and how we stack up against the S&P 500 and the "
                              "bond market.", on_screen=["Weekly review", "All four portfolios"])]
    for b in board:
        hold = sorted(led.holdings(b["key"]), key=lambda h: -h["unrealized_pct"])
        best = hold[0] if hold else None
        worst = hold[-1] if len(hold) > 1 else None
        txt = (f"{b['name']} is worth {money(b['nav'])}, {pct(b['return'], 2, True)} since "
               f"launch")
        if b.get("benchmark_return") is not None:
            txt += f", versus {pct(b['benchmark_return'], 2, True)} for its benchmark"
        txt += (f". It holds {b['positions']} positions with {pct(b['cash_pct'])} in cash, and "
                f"has collected {money(b['income'])} in income so far.")
        if best:
            txt += f" Leader: {best['symbol']} at {pct(best['unrealized_pct'], 1, True)}."
        if worst:
            txt += f" Laggard: {worst['symbol']} at {pct(worst['unrealized_pct'], 1, True)}."
        segs.append(Segment(key=b["key"], heading=b["short"], narration=txt,
                            on_screen=[money(b["nav"]), pct(b["return"], 2, True) + " since launch",
                                       f"{b['positions']} position{'s' if b['positions'] != 1 else ''}"]))
    segs.append(Segment(key="close", heading="Until Next Week",
                        narration=f"{config.DISCLAIMER_SPOKEN} {p['signature_close']}",
                        on_screen=["New pick every day"]))
    hists = {b["key"]: led.nav_history(b["key"]) for b in board}
    board_png = charts.scoreboard_chart(board, work / "chart_scoreboard.png", hists)
    alloc = {b["key"]: charts.allocation_chart(led.holdings(b["key"]),
                                               led.portfolio(b["key"])["cash"],
                                               config.PORTFOLIOS[b["key"]].name,
                                               b["color"], work / f"alloc_{b['key']}.png")
             for b in board}
    audio = [video.narrate(s.key, s.heading, s.narration, work / "audio") for s in segs]
    by_key = {s.key: s for s in segs}

    def slide_fn(seg, reveal, idx, png):
        spec = config.PORTFOLIOS.get(seg.key)
        return slides.long_slide(
            png, heading=seg.heading, ticker="WEEKLY", name="Portfolio Review",
            price=datetime.now(timezone.utc).strftime("%b %d, %Y"),
            portfolio_short=spec.short if spec else "ALL PORTFOLIOS",
            portfolio_color=spec.color if spec else config.BRAND["gold"],
            bullets=by_key[seg.key].on_screen[:reveal],
            chart=alloc.get(seg.key) or (board_png if seg.key == "cold_open" else None),
            hero_text="Plant it today. Harvest it tomorrow.", disclaimer_card=(idx == 0))
    mp4 = job / config.stamped("WEEKLY_review", "mp4")
    srt = job / config.stamped("WEEKLY_review", "srt")
    info = video.render_long(audio, slide_fn, {s.key: len(s.on_screen) for s in segs}, work,
                             mp4, srt)
    title = f"Weekly Scoreboard: 4 Portfolios vs the S&P 500 | {datetime.now(timezone.utc):%b %d, %Y}"
    desc = (compliance.description_header() +
            "Weekly review of all four Investing For Your Future model portfolios.\n\nCHAPTERS\n"
            + video.chapters_text(info["chapters"]) +
            compliance.description_footer("Weekly review", "All portfolios"))
    thumb = job / config.stamped("WEEKLY_thumbnail", "jpg")
    lead = max(board, key=lambda b: b["return"])
    slides.thumbnail(thumb, headline="WEEKLY SCOREBOARD", subtext=f"{lead['short']} LEADS",
                     ticker="WEEK", portfolio_short="ALL", portfolio_color=config.BRAND["gold"],
                     change_text=pct(lead["return"], 1, True))
    desc_path = job / config.stamped("WEEKLY_description", "txt")
    desc_path.write_text(desc)
    manifest = {"video": str(mp4), "captions": str(srt), "thumbnail": str(thumb), "title": title,
                "description": str(desc_path), "job_dir": str(job),
                "duration_seconds": round(info["duration"], 1), "published": {}}
    if publish:
        from publishers.youtube_publisher import upload_video
        flags = compliance.youtube_flags()
        manifest["published"] = upload_video(mp4, title, desc, ["investing", "portfolio update",
                                             "model portfolio", "S&P 500"], thumbnail_path=thumb,
                                             privacy=privacy, category_id=flags["category_id"],
                                             contains_synthetic_media=True)
    (job / config.stamped("WEEKLY_manifest", "json")).write_text(json.dumps(manifest, indent=2))
    _say(f"weekly review → {job}")
    return manifest
