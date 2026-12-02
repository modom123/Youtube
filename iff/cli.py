# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/cli.py
# Created:  2026-12-01 05:35 UTC
# Updated:  2026-12-02 02:35 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Command line: init, pick, mark (auto-update), scoreboard, holdings,
#           trades, sell, weekly, queue, export.
# ──────────────────────────────────────────────────────────────────────────────
"""Usage: python -m iff <command>  (or: python main.py iff <command>)"""
from __future__ import annotations

import sys

import click
from rich.console import Console
from rich.table import Table

from iff import config
from iff.facts import money, pct

console = Console()
class _PortfolioType(click.ParamType):
    """Accepts keys (aggressive) or names (maverick, paycheck, compounder, builder)."""
    name = "portfolio"

    def convert(self, value, param, ctx):
        try:
            return config.portfolio_key(value)
        except KeyError as e:
            self.fail(str(e).strip("'\""), param, ctx)


PORTFOLIO_CHOICE = _PortfolioType()


def _ledger():
    from iff.ledger import Ledger
    led = Ledger()
    led.init_portfolios()          # idempotent: creates the four portfolios on first use
    return led


@click.group()
def cli():
    """Investing For Your Future — daily pick → episode engine."""


@cli.command()
def init():
    """Create the four $100,000 portfolios (inception Dec 1, 2026)."""
    led = _ledger()
    created = led.init_portfolios()
    console.print(f"[green]Created:[/green] {', '.join(created) or 'already initialized'}")
    _print_board(led.scoreboard())


@cli.command()
@click.argument("query", nargs=-1, required=True)
@click.option("--portfolio", "-p", type=PORTFOLIO_CHOICE, help="Override the auto-chosen portfolio")
@click.option("--amount", type=float, help="Dollar amount (default: rules-based sizing)")
@click.option("--short", "--short-fx", "short", is_flag=True,
              help="Short sale (stocks/ETFs) or short the base currency (forex)")
@click.option("--leverage", type=float, default=1.0, show_default=True,
              help="Forex/commodity leverage (Maverick: up to 10 FX, 5 commodities)")
@click.option("--ipo", is_flag=True, help="Tag as an IPO")
@click.option("--offer-price", type=float, help="IPO not trading yet: book at this offer price")
@click.option("--name", "manual_name", default="", help="Name for --offer-price entries")
@click.option("--special", is_flag=True, help="Tag as a special situation")
@click.option("--thesis", default="", help="One-line thesis stored with the position")
@click.option("--no-trade", is_flag=True, help="Research episode only; don't book a trade")
@click.option("--no-render", is_flag=True, help="Book trade + script only; skip video")
@click.option("--no-shorts", is_flag=True)
@click.option("--publish", is_flag=True, help="Upload episode + Shorts to YouTube")
@click.option("--privacy", type=click.Choice(["private", "unlisted", "public"]), default="private")
@click.option("--publish-at", default=None, help="RFC3339 time to auto-publish")
@click.option("--template", is_flag=True, help="Use the offline template writer (no Claude)")
@click.option("--allow-unverified", is_flag=True, help="Publish even if compliance flags issues")
def pick(query, portfolio, amount, short, leverage, ipo, offer_price, manual_name, special,
         thesis, no_trade, no_render, no_shorts, publish, privacy, publish_at, template,
         allow_unverified):
    """Today's pick. QUERY = ticker, company/fund name, option, or forex pair.

    \b
    Examples:
      python -m iff pick O
      python -m iff pick "Realty Income"
      python -m iff pick MSFT -p growth_income
      python -m iff pick "AAPL 2027-06-18 C 250"        # long call (Maverick)
      python -m iff pick AUD/JPY --leverage 10           # forex cross, 10:1 (Maverick)
      python -m iff pick gold --leverage 5               # commodity (Maverick)
      python -m iff pick TSLA --short -p maverick        # short sale
      python -m iff pick NEWCO --ipo --offer-price 18 --name "NewCo Inc"
      python -m iff pick KD --special --thesis "Spin-off discount"
    """
    from iff.market_data import manual_snapshot
    from iff.pipeline import run_pick
    q = " ".join(query)
    snap = manual_snapshot(q, manual_name, offer_price) if offer_price else None
    tag = "special_situation" if special else "ipo" if ipo else "core"
    try:
        m = run_pick(q, portfolio=portfolio, amount=amount, direction=-1 if short else 1,
                     tag=tag, thesis=thesis, snapshot=snap, leverage=leverage,
                     trade=not no_trade, render=not no_render, make_shorts=not no_shorts,
                     publish=publish, privacy=privacy, publish_at=publish_at,
                     force_template=template, allow_unverified=allow_unverified)
    except Exception as e:  # noqa: BLE001
        console.print(f"[bold red]Error:[/bold red] {e}")
        sys.exit(1)
    t = Table(title=f"{m['ticker']} → {config.PORTFOLIOS[m['portfolio']].name}")
    t.add_column("Item", style="cyan")
    t.add_column("Value")
    t.add_row("Title", m.get("title", ""))
    t.add_row("Writer", m["writer"])
    t.add_row("Compliance", m["compliance"])
    t.add_row("Words", str(m["words"]))
    if m.get("duration_seconds"):
        t.add_row("Episode length", f"{m['duration_seconds'] / 60:.1f} min")
    for k, v in m["files"].items():
        t.add_row(k, v)
    for sh in m.get("shorts", []):
        t.add_row("short", f"{sh['video']} ({sh['duration_seconds']:.0f}s)")
    console.print(t)


@cli.command()
def mark():
    """Auto-update: prices, dividends, interest, option expiry, benchmarks."""
    led = _ledger()
    rep = led.mark()
    console.print(f"[green]Marked {rep['date']}[/green] · priced {rep['priced']} · "
                  f"dividends {len(rep['dividends'])} · expired {len(rep['expired'])}")
    if rep["missing_prices"]:
        console.print(f"[yellow]Missing prices:[/yellow] {', '.join(rep['missing_prices'])}")
    for d in rep["dividends"]:
        console.print(f"  💵 {d['portfolio']}: {d['symbol']} {money(d['amount'])} (ex {d['ex_date']})")
    for e in rep["expired"]:
        console.print(f"  ⌛ {e['portfolio']}: {e['symbol']} expired, intrinsic {money(e['intrinsic'])}")
    _print_board(led.scoreboard())
    led.export()


def _print_board(board):
    t = Table(title="Scoreboard (since Dec 1, 2026)")
    for col in ("Portfolio", "Value", "Return", "Benchmark", "Bench return", "Positions", "Cash",
                "Income"):
        t.add_column(col)
    for b in board:
        r = b["return"]
        br = b["benchmark_return"]
        t.add_row(b["name"], money(b["nav"]),
                  f"[{'green' if r >= 0 else 'red'}]{pct(r, 2, True)}[/]",
                  b["benchmark_label"], pct(br, 2, True) if br is not None else "—",
                  f"{b['positions']}/{b['min_positions']}–{b['max_positions']}",
                  pct(b["cash_pct"]), money(b["income"]))
    console.print(t)


@cli.command()
def scoreboard():
    """Show all portfolios vs benchmarks (no refresh; run `mark` to update)."""
    _print_board(_ledger().scoreboard())


@cli.command()
@click.argument("portfolio", type=PORTFOLIO_CHOICE)
def holdings(portfolio):
    """List open positions with weights and P&L."""
    led = _ledger()
    t = Table(title=config.PORTFOLIOS[portfolio].name)
    for col in ("Symbol", "Type", "Qty", "Cost", "Value", "Weight", "P&L", "Opened"):
        t.add_column(col)
    for h in led.holdings(portfolio):
        t.add_row(h["symbol"], h["asset_type"] + (" ★" if h["tag"] == "special_situation" else ""),
                  f"{h['quantity']:,.4g}", money(h["cost_basis"]), money(h["market_value"]),
                  pct(h["weight"]), pct(h["unrealized_pct"], 1, True), h["opened_at"])
    console.print(t)
    console.print(f"Cash: {money(led.portfolio(portfolio)['cash'])}")


@cli.command()
@click.option("--portfolio", "-p", type=PORTFOLIO_CHOICE)
@click.option("--limit", default=30)
def trades(portfolio, limit):
    """Recent trades."""
    t = Table(title="Trades")
    for col in ("Date", "Portfolio", "Side", "Symbol", "Qty", "Price", "Amount", "Note"):
        t.add_column(col)
    for r in _ledger().trades(portfolio, limit):
        t.add_row(r["trade_date"], r["portfolio"], r["side"], r["symbol"], f"{r['quantity']:,.4g}",
                  money(r["price"]), money(r["amount"]), r["note"] or "")
    console.print(t)


@cli.command()
@click.argument("portfolio", type=PORTFOLIO_CHOICE)
@click.argument("symbol")
@click.option("--quantity", type=float, help="Default: entire position")
@click.option("--price", type=float, help="Default: latest market price")
def sell(portfolio, symbol, quantity, price):
    """Sell / close a position."""
    led = _ledger()
    pos = led.find_open(portfolio, symbol.upper())
    if not pos:
        console.print(f"[red]No open {symbol} in {portfolio}[/red]")
        sys.exit(1)
    if price is None:
        from iff import market_data as md
        price = md.get_last_prices([pos["symbol"]]).get(pos["symbol"])
        if price is None:
            console.print("[red]No market price; pass --price[/red]")
            sys.exit(1)
    r = led.sell(portfolio, pos["symbol"], price, quantity)
    console.print(f"[green]{r.side.title()}[/green] {qty_fmt(r.quantity)} {pos['symbol']} @ "
                  f"{price:,.4f} · cash {money(r.cash_delta)} · realized "
                  f"{money(r.realized)}")


@cli.command()
@click.option("--publish", is_flag=True)
@click.option("--privacy", type=click.Choice(["private", "unlisted", "public"]), default="private")
def weekly(publish, privacy):
    """Render the weekly scoreboard / holdings review episode."""
    from iff.pipeline import run_weekly
    m = run_weekly(publish=publish, privacy=privacy)
    console.print(m)


@cli.group()
def queue():
    """Manage the daily pick queue (one line per pick)."""


@queue.command("add")
@click.argument("query", nargs=-1, required=True)
@click.option("--portfolio", "-p", type=PORTFOLIO_CHOICE)
def queue_add(query, portfolio):
    from iff.schedule import Autopilot
    Autopilot(_ledger()).enqueue(" ".join(query), portfolio, added_by="CLI")
    console.print(f"queued: {' '.join(query)}{f' → {portfolio}' if portfolio else ''}")


@queue.command("list")
def queue_list():
    from iff.schedule import Autopilot
    items = Autopilot(_ledger()).queue()
    for i, it in enumerate(items, 1):
        console.print(f"{i}. {it['query']}{' → ' + it['portfolio'] if it['portfolio'] else ''}")
    if not items:
        console.print("(empty)")


@queue.command("run")
@click.option("--publish", is_flag=True)
@click.option("--privacy", type=click.Choice(["private", "unlisted", "public"]), default="private")
def queue_run(publish, privacy):
    """Pop the next queued pick and produce an episode now (prefer `daily`)."""
    from iff.pipeline import run_pick
    from iff.schedule import Autopilot
    ap = Autopilot(_ledger())
    ap.import_queue_file()
    item = ap._pop()
    if not item:
        console.print("[yellow]Queue empty — running auto-update only[/yellow]")
        ap.ledger.mark()
        return
    run_pick(item["query"], portfolio=item["portfolio"], publish=publish, privacy=privacy)


def qty_fmt(q: float) -> str:
    return f"{q:,.4f}".rstrip("0").rstrip(".")


def _admin_hub():
    from iff.hub import Actor, Hub
    return Hub(_ledger()), Actor(name="Desk (CLI)", email="", is_admin=True)


@cli.command()
@click.argument("query", nargs=-1, required=True)
@click.option("--portfolio", "-p", type=PORTFOLIO_CHOICE, required=True)
@click.option("--reason", "-r", "reasons", multiple=True,
              help="Give exactly 3: -r 'Market leader' -r 'Revenue growth' -r 'Buying opportunity'")
@click.option("--thesis", default="", help="Optional longer notes")
@click.option("--amount", type=float, help="USD (forex: the margin). Default: rules sizing")
@click.option("--units", type=float, help="Forex: base-currency units, e.g. 3000 for AUD/JPY")
@click.option("--leverage", type=float, default=1.0, show_default=True)
@click.option("--short", is_flag=True)
@click.option("--ipo", is_flag=True)
@click.option("--conviction", type=click.IntRange(1, 5))
@click.option("--target", type=float)
@click.option("--stop", type=float)
@click.option("--horizon", default="")
@click.option("--preview", is_flag=True, help="Check rules and sizing only")
def buy(query, portfolio, reasons, thesis, amount, units, leverage, short, ipo, conviction,
        target, stop, horizon, preview):
    """Book a trade without making an episode (logged as a decision).

    \b
      python -m iff buy NVDA -p builder -r "Market leader" -r "Revenue growth" \\
          -r "Buying opportunity after CEO controversy"
      python -m iff buy AUD/JPY --units 3000 -p maverick -r ... -r ... -r ...
    """
    hub, actor = _admin_hub()
    q = " ".join(query)
    kw = {"amount": amount, "units": units, "leverage": leverage,
          "direction": -1 if short else 1, "tag": "ipo" if ipo else "core"}
    try:
        if preview:
            console.print(hub.preview_buy(actor, portfolio, q, **kw))
            return
        r = hub.buy(actor, portfolio, q, thesis, conviction=conviction, target_price=target,
                    stop_price=stop, horizon=horizon, reasons=list(reasons), **kw)
    except Exception as e:  # noqa: BLE001
        console.print(f"[bold red]Error:[/bold red] {e}")
        sys.exit(1)
    fx_note = (f" margin ({r['leverage']:g}x)" if r["asset_type"] in ("forex", "commodity")
               else "")
    console.print(f"[green]{r['action'].upper()}[/green] {qty_fmt(r['quantity'])} {r['symbol']} "
                  f"@ {r['price']:,.4f} · {money(r['amount'])}{fx_note} · "
                  f"decision #{r['decision_id']}")


@cli.command()
@click.argument("symbol")
@click.option("--portfolio", "-p", type=PORTFOLIO_CHOICE, default="maverick", show_default=True)
@click.option("--name", required=True, help='e.g. "Acme Corp 8.5% 2031"')
@click.option("--price", type=float, required=True, help="Price as % of par, e.g. 96.5")
@click.option("--coupon", type=float, required=True, help="Annual coupon, e.g. 8.5 (percent)")
@click.option("--maturity", required=True, help="YYYY-MM-DD")
@click.option("--amount", type=float, help="USD to invest (default: rules sizing)")
@click.option("--reason", "-r", "reasons", multiple=True, help="Exactly 3 reasons")
@click.option("--thesis", default="")
def bond(symbol, portfolio, name, price, coupon, maturity, amount, reasons, thesis):
    """Buy an individual (high-yield) bond. Coupon accrues daily; par at maturity."""
    hub, actor = _admin_hub()
    manual = {"symbol": symbol, "name": name, "price": price, "kind": "bond",
              "coupon": coupon, "maturity": maturity}
    try:
        r = hub.buy(actor, portfolio, symbol, thesis, amount=amount, manual=manual,
                    reasons=list(reasons))
    except Exception as e:  # noqa: BLE001
        console.print(f"[bold red]Error:[/bold red] {e}")
        sys.exit(1)
    console.print(f"[green]Bought[/green] ${r['quantity']:,.0f} face of {r['name']} @ "
                  f"{r['price']} = {money(r['amount'])} · decision #{r['decision_id']}")


@cli.command()
@click.argument("portfolio", type=PORTFOLIO_CHOICE)
@click.argument("symbol")
@click.argument("price", type=float)
def price(portfolio, symbol, price):
    """Set a manual price (bonds: % of par; IPOs before listing)."""
    _ledger().set_price(portfolio, symbol, price)
    console.print(f"{symbol.upper()} marked at {price}")


@cli.command()
@click.argument("portfolio", type=PORTFOLIO_CHOICE)
@click.argument("symbol")
def position(portfolio, symbol):
    """P&L attribution for one position: capital gain/loss vs income (carry, dividends…)."""
    from iff.market_data import parse_instrument
    sym = parse_instrument(symbol)["symbol"].upper() if "/" in symbol else symbol.upper()
    rep = _ledger().position_report(portfolio, sym)
    p = rep["position"]
    t = Table(title=f"{p['symbol']} — {p['name']} ({'open' if rep['open'] else 'closed'})")
    t.add_column("Item", style="cyan")
    t.add_column("Value")
    t.add_row("Quantity", qty_fmt(p["quantity"]) + (f" {rep['fx']['base']}" if "fx" in rep else ""))
    t.add_row("Entry / last", f"{p['entry_price']:,.4f} / {(p['last_price'] or 0):,.4f}")
    if "fx" in rep:
        fx = rep["fx"]
        t.add_row("Leverage / margin", f"{fx['leverage']:g}x / {money(fx['margin'])}")
        t.add_row("Notional (USD)", money(fx["notional_usd"]))
        t.add_row(f"P&L in {fx['quote']}", f"{fx['pnl_in_quote']:,.2f} {fx['quote']}")
        if fx["carry_rate_long"] is not None:
            t.add_row("Carry rate", pct(fx["carry_rate_long"] * (p["direction"] or 1), 2, True))
    t.add_row("Cost basis", money(p["cost_basis"]))
    t.add_row("Market value", money(rep["market_value"]))
    t.add_row("Unrealized capital P&L", money(rep["unrealized"]))
    t.add_row("Realized capital P&L", money(rep["realized"]))
    for k, v in rep["income_detail"].items():
        t.add_row(f"Income — {k.replace('_', ' ')}", money(v))
    t.add_row("[bold]Total P&L[/bold]", f"[bold]{money(rep['total_pl'])}[/bold]")
    console.print(t)


@cli.command()
@click.argument("portfolio", type=PORTFOLIO_CHOICE)
def stats(portfolio):
    """Monthly income, cost basis, gains/losses, 1M/3M/6M/1Y/YTD/cumulative returns."""
    a = _ledger().analytics(portfolio)
    t = Table(title=f"{config.PORTFOLIOS[portfolio].name} — as of {a['as_of'] or 'today'}")
    t.add_column("Metric", style="cyan")
    t.add_column("Value")
    for label, key in (("Value", "nav"), ("Cash", "cash"), ("Cost basis (open longs)", "cost_basis"),
                       ("Short-sale proceeds (open)", "short_proceeds"),
                       ("Unrealized gains", "unrealized_gains"),
                       ("Unrealized losses", "unrealized_losses"),
                       ("Realized gains", "realized_gains"), ("Realized losses", "realized_losses"),
                       ("Income received", "income_total"), ("Avg income / month", "income_avg_month"),
                       ("Total gain since launch", "total_gain")):
        t.add_row(label, money(a[key]))
    console.print(t)
    r = Table(title="Returns vs benchmark")
    for c in ("Period", "Portfolio", "Benchmark"):
        r.add_column(c)
    for k, v in a["returns"].items():
        r.add_row(k, pct(v["portfolio"], 2, True) if v["portfolio"] is not None else
                  f"[dim]{v.get('note', '—')}[/dim]",
                  pct(v["benchmark"], 2, True) if v.get("benchmark") is not None else "—")
    console.print(r)
    if a["monthly_income"]:
        m = Table(title="Monthly income")
        kinds = sorted({k for row in a["monthly_income"] for k in row} - {"month", "total"})
        for c in ["Month", *kinds, "Total"]:
            m.add_column(c)
        for row in a["monthly_income"]:
            m.add_row(row["month"], *[money(row.get(k)) if row.get(k) else "" for k in kinds],
                      money(row["total"]))
        console.print(m)


@cli.group(name="fx-rates", invoke_without_command=True)
@click.pass_context
def fx_rates(ctx):
    """Show / set the interest rates used for FX carry."""
    if ctx.invoked_subcommand:
        return
    t = Table(title="FX carry rates (annual)")
    for c in ("Currency", "Rate", "Source", "Updated"):
        t.add_column(c)
    for ccy, v in sorted(_ledger().fx_rates().items()):
        t.add_row(ccy, pct(v["rate"], 2), v["source"], v["updated_at"] or "—")
    console.print(t)


@fx_rates.command("set")
@click.argument("currency")
@click.argument("rate", type=float)
def fx_rates_set(currency, rate):
    """RATE as decimal (0.036) or percent (3.6)."""
    r = rate / 100 if abs(rate) > 1 else rate
    _ledger().set_fx_rate(currency, r)
    console.print(f"{currency.upper()} = {r:.2%}")


@cli.command()
@click.argument("portfolio", type=PORTFOLIO_CHOICE)
@click.argument("name")
@click.option("--email", default="", help="Login email that grants trading rights")
@click.option("--title", default="")
def manager(portfolio, name, email, title):
    """Assign a portfolio manager."""
    hub, _ = _admin_hub()
    console.print(hub.set_manager(portfolio, name, email, title))


@cli.command()
@click.option("--force", is_flag=True, help="Run even if today's run already happened")
@click.option("--no-publish", is_flag=True, help="Render only, don't upload")
@click.option("--scheduled", is_flag=True, hidden=True)
def daily(force, no_publish, scheduled):
    """Today's autopilot run: update → pick → render → schedule uploads (once per day)."""
    from iff.schedule import Autopilot
    ap = Autopilot(_ledger())
    r = ap.run_daily(force=force, publish=False if no_publish else None)
    console.print(f"[bold]{r['status']}[/bold] {r['day']}")
    for k in ("pick", "episode", "upload", "weekly", "error"):
        if r.get(k):
            console.print(f"  {k}: {r[k]}")
    if r["status"] == "failed":
        sys.exit(1)


@cli.command()
@click.option("--enable/--disable", default=None, help="Master switch for the daily run")
@click.option("--auto-publish/--no-auto-publish", default=None)
@click.option("--privacy", type=click.Choice(["public", "unlisted", "private"]))
@click.option("--run-time", help="HH:MM New York time")
@click.option("--episode-time", help="HH:MM")
@click.option("--short-times", help="Comma list, e.g. 08:00,12:00,15:00")
def schedule(enable, auto_publish, privacy, run_time, episode_time, short_times):
    """Show or change the daily posting schedule."""
    from iff import youtube
    from iff.schedule import Autopilot
    ap = Autopilot(_ledger())
    ch = {k: v for k, v in {"enabled": enable, "auto_publish": auto_publish,
                            "privacy": privacy, "run_time": run_time,
                            "episode_time": episode_time}.items() if v is not None}
    if short_times:
        ch["short_times"] = [t.strip() for t in short_times.split(",")]
    s = ap.update_settings(**ch) if ch else ap.settings()
    console.print(s)
    p = ap.plan()
    console.print(f"Next run {p['run_at']:%a %b %d %H:%M %Z} · episode live {p['episode_at']:%a %H:%M}"
                  f" · Shorts {', '.join(f'{t:%a %H:%M}' for t in p['short_times'])}")
    console.print(f"Next pick: {ap.next_pick_preview()}")
    console.print(f"Channel: {youtube.status()}")


@queue.command("import")
def queue_import():
    """Move lines from data/iff/pick_queue.txt into the autopilot queue."""
    from iff.schedule import Autopilot
    console.print(f"imported {Autopilot(_ledger()).import_queue_file()} picks")


@cli.group()
def users():
    """Logins for the investing site (separate from Social Optimize)."""


@users.command("add")
@click.argument("email")
@click.option("--name", default="")
@click.option("--admin", is_flag=True, help="Give admin rights")
@click.password_option(help="10+ characters")
def users_add(email, name, admin, password):
    from iff.accounts import AccountError, Accounts
    try:
        u = Accounts(_ledger()).create(email, name, password, is_admin=admin)
    except AccountError as e:
        console.print(f"[red]{e}[/red]")
        sys.exit(1)
    console.print(f"[green]Created[/green] {u.email} ({'admin' if u.is_admin else 'manager'})")


@users.command("list")
def users_list():
    from iff.accounts import Accounts
    t = Table(title="Investing site logins")
    for c in ("Email", "Name", "Role", "Last sign-in"):
        t.add_column(c)
    for u in Accounts(_ledger()).list():
        t.add_row(u["email"], u["name"], "admin" if u["is_admin"] else "manager",
                  u["last_login"] or "—")
    console.print(t)


@users.command("reset")
@click.argument("email")
@click.password_option(help="New password, 10+ characters")
def users_reset(email, password):
    from iff.accounts import AccountError, Accounts
    try:
        Accounts(_ledger()).set_password(email, password)
    except AccountError as e:
        console.print(f"[red]{e}[/red]")
        sys.exit(1)
    console.print("Password updated")


@cli.command()
@click.option("--port", default=5050, show_default=True)
def serve(port):
    """Run the investing site locally (development server)."""
    import os
    if not os.getenv("IFF_BASE_URL"):
        config.BASE_URL = f"http://localhost:{port}"     # config is already loaded
    from iff.server import create_app
    create_app().run(host="127.0.0.1", port=port, debug=False)


@cli.command()
def export():
    """Write a timestamped JSON backup of the ledger."""
    console.print(str(_ledger().export()))


if __name__ == "__main__":
    cli()
