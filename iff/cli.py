# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/cli.py
# Created:  2026-12-01 05:35 UTC
# Updated:  2026-12-01 05:35 UTC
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
PORTFOLIO_CHOICE = click.Choice(list(config.PORTFOLIOS))


def _ledger():
    from iff.ledger import Ledger
    return Ledger()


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
@click.option("--short-fx", is_flag=True, help="Forex: short the base currency")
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
def pick(query, portfolio, amount, short_fx, special, thesis, no_trade, no_render, no_shorts,
         publish, privacy, publish_at, template, allow_unverified):
    """Today's pick. QUERY = ticker, company/fund name, option, or forex pair.

    \b
    Examples:
      python -m iff pick O
      python -m iff pick "Realty Income"
      python -m iff pick MSFT -p growth_income
      python -m iff pick "AAPL 2027-06-18 C 250"        # long call (Aggressive)
      python -m iff pick EUR/USD --short-fx              # forex (Aggressive)
      python -m iff pick KD --special --thesis "Spin-off discount"
    """
    from iff.pipeline import run_pick
    q = " ".join(query)
    try:
        m = run_pick(q, portfolio=portfolio, amount=amount, direction=-1 if short_fx else 1,
                     tag="special_situation" if special else "core", thesis=thesis,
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
    proceeds = led.sell(portfolio, pos["symbol"], price, quantity)
    console.print(f"[green]Sold[/green] {pos['symbol']} for {money(proceeds)}")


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
    config.QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
    line = " ".join(query) + (f" | {portfolio}" if portfolio else "")
    with open(config.QUEUE_FILE, "a") as f:
        f.write(line + "\n")
    console.print(f"queued: {line}")


@queue.command("list")
def queue_list():
    if not config.QUEUE_FILE.exists():
        console.print("(empty)")
        return
    console.print(config.QUEUE_FILE.read_text() or "(empty)")


@queue.command("run")
@click.option("--publish", is_flag=True)
@click.option("--privacy", type=click.Choice(["private", "unlisted", "public"]), default="private")
def queue_run(publish, privacy):
    """Pop the next queued pick and produce today's episode (use from cron)."""
    from iff.pipeline import pop_queue, run_pick
    item = pop_queue()
    if not item:
        console.print("[yellow]Queue empty — running auto-update only[/yellow]")
        _ledger().mark()
        return
    q, pk = item
    run_pick(q, portfolio=pk, publish=publish, privacy=privacy)


@cli.command()
def export():
    """Write a timestamped JSON backup of the ledger."""
    console.print(str(_ledger().export()))


if __name__ == "__main__":
    cli()
