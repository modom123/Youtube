# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/market_data.py
# Created:  2026-12-01 04:00 UTC
# Updated:  2026-12-01 09:15 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  yfinance data layer: resolve ticker/name, build a verified fact
#           snapshot (price, fundamentals, dividends, returns, risk).
# ──────────────────────────────────────────────────────────────────────────────
"""Market data via yfinance.

Every number that appears in a video must come from a `Snapshot`. The script
writer is only allowed to use the snapshot's fact sheet, and the compliance
fact-guard checks narration against it.
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Optional

import pandas as pd

log = logging.getLogger("iff.market_data")

_TICKER_RE = re.compile(r"^[A-Za-z0-9.\-^=]{1,10}$")


class MarketDataError(RuntimeError):
    pass


def _yf():
    try:
        import yfinance as yf
    except ImportError as e:  # pragma: no cover
        raise MarketDataError("yfinance is not installed — pip install yfinance") from e
    return yf


def _num(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


@dataclass
class Snapshot:
    ticker: str
    name: str
    quote_type: str                    # EQUITY | ETF | MUTUALFUND | ...
    as_of: str                         # ISO timestamp of the price
    price: float
    currency: str = "USD"
    sector: str = ""
    industry: str = ""
    country: str = ""
    summary: str = ""
    website: str = ""
    employees: Optional[int] = None
    market_cap: Optional[float] = None
    # valuation
    trailing_pe: Optional[float] = None
    forward_pe: Optional[float] = None
    price_to_book: Optional[float] = None
    # income
    dividend_yield: Optional[float] = None       # trailing-12m, decimal
    annual_dividend: Optional[float] = None      # $ per share, trailing 12m
    payout_ratio: Optional[float] = None
    pay_frequency: str = "none"                  # monthly | quarterly | semiannual | annual | none
    dividend_growth_5y: Optional[float] = None   # CAGR, decimal
    # growth & quality
    revenue_growth: Optional[float] = None
    earnings_growth: Optional[float] = None
    profit_margin: Optional[float] = None
    return_on_equity: Optional[float] = None
    debt_to_equity: Optional[float] = None       # ratio (not %)
    free_cash_flow: Optional[float] = None
    total_revenue: Optional[float] = None
    # risk & returns
    beta: Optional[float] = None
    high_52w: Optional[float] = None
    low_52w: Optional[float] = None
    return_1y: Optional[float] = None            # total return, decimal
    return_3y_ann: Optional[float] = None
    return_5y_ann: Optional[float] = None
    volatility_1y: Optional[float] = None        # annualized stdev
    max_drawdown_5y: Optional[float] = None
    # analysts
    analyst_target: Optional[float] = None
    analyst_count: Optional[int] = None
    analyst_rating: str = ""
    # ETF-only
    expense_ratio: Optional[float] = None
    fund_family: str = ""
    category: str = ""
    total_assets: Optional[float] = None
    source: str = "Yahoo Finance via yfinance"
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Snapshot":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


# ── Resolution ────────────────────────────────────────────────────────────────
def resolve_symbol(query: str) -> str:
    """Turn a ticker or company/fund name into a Yahoo ticker symbol."""
    q = (query or "").strip()
    if not q:
        raise MarketDataError("Empty ticker/name")
    yf = _yf()
    if _TICKER_RE.match(q) and " " not in q:
        sym = q.upper()
        try:
            hist = yf.Ticker(sym).history(period="5d", auto_adjust=False)
            if not hist.empty:
                return sym
        except Exception as e:  # noqa: BLE001
            log.debug("direct lookup %s failed: %s", sym, e)
    try:
        quotes = yf.Search(q, max_results=8).quotes or []
    except Exception as e:  # noqa: BLE001
        raise MarketDataError(f"Search failed for {q!r}: {e}") from e
    preferred = [x for x in quotes if x.get("quoteType") in ("EQUITY", "ETF", "MUTUALFUND")]
    us = [x for x in preferred if "." not in x.get("symbol", "")]
    pick = (us or preferred or quotes or [None])[0]
    if not pick:
        raise MarketDataError(f"No security found for {q!r}")
    return pick["symbol"].upper()


# ── Helpers on price history ─────────────────────────────────────────────────
def _ann_return(series: pd.Series, years: float) -> Optional[float]:
    if series is None or series.empty:
        return None
    end = series.index[-1]
    start_target = end - pd.Timedelta(days=int(365.25 * years))
    window = series[series.index >= start_target]
    if window.empty or (window.index[0] - start_target).days > 10:
        return None
    first, last = float(window.iloc[0]), float(window.iloc[-1])
    if first <= 0:
        return None
    total = last / first - 1
    return total if years == 1 else (1 + total) ** (1 / years) - 1


def _max_drawdown(series: pd.Series) -> Optional[float]:
    if series is None or series.empty:
        return None
    peak = series.cummax()
    dd = series / peak - 1
    return float(dd.min())


def _dividend_stats(divs: pd.Series, price: float, now: pd.Timestamp) -> dict:
    out = {"annual_dividend": None, "dividend_yield": None, "pay_frequency": "none",
           "dividend_growth_5y": None}
    if divs is None or divs.empty:
        return out
    divs = divs.copy()
    if divs.index.tz is not None:
        now = now.tz_convert(divs.index.tz) if now.tzinfo else now.tz_localize(divs.index.tz)
    last12 = divs[divs.index > now - pd.Timedelta(days=366)]
    if not last12.empty:
        ttm = float(last12.sum())
        out["annual_dividend"] = round(ttm, 4)
        out["dividend_yield"] = ttm / price if price else None
        n = len(last12)
        out["pay_frequency"] = (
            "monthly" if n >= 11 else "quarterly" if n >= 4 else
            "semiannual" if n >= 2 else "annual"
        )
    # 5-year dividend CAGR using trailing-12m sums
    prior = divs[(divs.index > now - pd.Timedelta(days=366 + 365 * 5)) &
                 (divs.index <= now - pd.Timedelta(days=365 * 5))]
    if not last12.empty and not prior.empty and float(prior.sum()) > 0:
        out["dividend_growth_5y"] = (float(last12.sum()) / float(prior.sum())) ** (1 / 5) - 1
    return out


# ── Snapshot ──────────────────────────────────────────────────────────────────
def get_snapshot(query: str) -> Snapshot:
    """Fetch a full, verified snapshot for a ticker or name."""
    yf = _yf()
    sym = resolve_symbol(query)
    t = yf.Ticker(sym)
    try:
        info = t.info or {}
    except Exception as e:  # noqa: BLE001
        log.warning("info fetch failed for %s: %s", sym, e)
        info = {}
    hist = t.history(period="5y", auto_adjust=False, actions=True)
    if hist.empty:
        raise MarketDataError(f"No price history for {sym}")
    close = hist["Close"].dropna()
    adj = hist["Adj Close"].dropna() if "Adj Close" in hist else close
    price = _num(info.get("regularMarketPrice")) or _num(info.get("currentPrice")) or float(close.iloc[-1])
    as_of = close.index[-1].to_pydatetime()
    rmt = info.get("regularMarketTime")
    if isinstance(rmt, (int, float)) and rmt > 0:
        as_of = datetime.fromtimestamp(rmt, tz=timezone.utc)
    now = close.index[-1]

    divs = t.dividends if hasattr(t, "dividends") else pd.Series(dtype=float)
    dstats = _dividend_stats(divs, price, now)

    rets = adj.pct_change().dropna()
    last_year = rets[rets.index > now - pd.Timedelta(days=366)]
    vol = float(last_year.std() * math.sqrt(252)) if len(last_year) > 20 else None

    dte = _num(info.get("debtToEquity"))
    exp = _num(info.get("netExpenseRatio")) or _num(info.get("annualReportExpenseRatio"))
    if exp is not None and exp > 0.05:   # yfinance sometimes returns percent units
        exp = exp / 100

    snap = Snapshot(
        ticker=sym,
        name=info.get("longName") or info.get("shortName") or sym,
        quote_type=(info.get("quoteType") or "EQUITY").upper(),
        as_of=as_of.isoformat(),
        price=round(float(price), 4),
        currency=info.get("currency") or "USD",
        sector=info.get("sector") or info.get("category") or "",
        industry=info.get("industry") or "",
        country=info.get("country") or "",
        summary=(info.get("longBusinessSummary") or "").strip(),
        website=info.get("website") or "",
        employees=info.get("fullTimeEmployees"),
        market_cap=_num(info.get("marketCap")),
        trailing_pe=_num(info.get("trailingPE")),
        forward_pe=_num(info.get("forwardPE")),
        price_to_book=_num(info.get("priceToBook")),
        dividend_yield=dstats["dividend_yield"],
        annual_dividend=dstats["annual_dividend"],
        payout_ratio=_num(info.get("payoutRatio")),
        pay_frequency=dstats["pay_frequency"],
        dividend_growth_5y=dstats["dividend_growth_5y"],
        revenue_growth=_num(info.get("revenueGrowth")),
        earnings_growth=_num(info.get("earningsGrowth")),
        profit_margin=_num(info.get("profitMargins")),
        return_on_equity=_num(info.get("returnOnEquity")),
        debt_to_equity=(dte / 100) if dte is not None else None,
        free_cash_flow=_num(info.get("freeCashflow")),
        total_revenue=_num(info.get("totalRevenue")),
        beta=_num(info.get("beta")) or _num(info.get("beta3Year")),
        high_52w=_num(info.get("fiftyTwoWeekHigh")),
        low_52w=_num(info.get("fiftyTwoWeekLow")),
        return_1y=_ann_return(adj, 1),
        return_3y_ann=_ann_return(adj, 3),
        return_5y_ann=_ann_return(adj, 5),
        volatility_1y=vol,
        max_drawdown_5y=_max_drawdown(adj),
        analyst_target=_num(info.get("targetMeanPrice")),
        analyst_count=info.get("numberOfAnalystOpinions"),
        analyst_rating=(info.get("recommendationKey") or "").replace("_", " "),
        expense_ratio=exp,
        fund_family=info.get("fundFamily") or "",
        category=info.get("category") or "",
        total_assets=_num(info.get("totalAssets")),
    )
    return snap


def get_history(symbol: str, period: str = "1y", adjusted: bool = False) -> pd.Series:
    """Daily close series (adjusted = total-return series)."""
    yf = _yf()
    hist = yf.Ticker(symbol).history(period=period, auto_adjust=False)
    if hist.empty:
        raise MarketDataError(f"No history for {symbol}")
    col = "Adj Close" if adjusted and "Adj Close" in hist else "Close"
    s = hist[col].dropna()
    s.index = s.index.tz_localize(None) if s.index.tz is not None else s.index
    return s


def get_dividends(symbol: str) -> pd.Series:
    yf = _yf()
    d = yf.Ticker(symbol).dividends
    if d is None or d.empty:
        return pd.Series(dtype=float)
    d.index = d.index.tz_localize(None) if d.index.tz is not None else d.index
    return d


def get_last_prices(symbols: list[str]) -> dict[str, float]:
    """Last close for each symbol (batch)."""
    if not symbols:
        return {}
    yf = _yf()
    out: dict[str, float] = {}
    data = yf.download(sorted(set(symbols)), period="7d", auto_adjust=False,
                       progress=False, group_by="ticker", threads=True)
    for s in set(symbols):
        try:
            col = data[s]["Close"] if len(set(symbols)) > 1 else data["Close"]
            if isinstance(col, pd.DataFrame):
                col = col.iloc[:, 0]
            v = col.dropna()
            if not v.empty:
                out[s] = float(v.iloc[-1])
        except Exception:  # noqa: BLE001
            try:
                out[s] = float(get_history(s, "7d").iloc[-1])
            except Exception as e:  # noqa: BLE001
                log.warning("price unavailable for %s: %s", s, e)
    return out


def get_cash_yield() -> float:
    """Current 13-week T-bill yield (decimal). Falls back to 0."""
    try:
        s = get_history("^IRX", "7d")
        return float(s.iloc[-1]) / 100.0
    except Exception:  # noqa: BLE001
        return 0.0


# ── Instruments: options, forex, commodities (Maverick portfolio) ────────────
_OCC_RE = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")
_HUMAN_OPT_RE = re.compile(
    r"^([A-Za-z.]{1,6})\s+(\d{4}-\d{2}-\d{2})\s+([CPcp]|call|put|CALL|PUT)\s+(\d+(?:\.\d+)?)$")
_FX_RE = re.compile(r"^([A-Za-z]{3})[/ ]?([A-Za-z]{3})(=X)?$")


def occ_symbol(underlying: str, expiry: str, opt_type: str, strike: float) -> str:
    """Build an OCC contract symbol, e.g. AAPL270115C00250000."""
    yymmdd = datetime.strptime(expiry, "%Y-%m-%d").strftime("%y%m%d")
    return f"{underlying.upper()}{yymmdd}{opt_type.upper()[0]}{int(round(strike * 1000)):08d}"


def parse_instrument(query: str) -> dict:
    """Classify a user query as option, forex, or security (stock/ETF/fund)."""
    q = (query or "").strip()
    from iff import config as _cfg
    if q.lower() in _cfg.COMMODITIES:
        sym, unit = _cfg.COMMODITIES[q.lower()]
        return {"asset_type": "commodity", "symbol": sym, "unit": unit, "label": q.title()}
    if q.upper().endswith("=F"):
        unit = next((u for s_, u in _cfg.COMMODITIES.values() if s_ == q.upper()), "unit")
        return {"asset_type": "commodity", "symbol": q.upper(), "unit": unit, "label": q.upper()}
    m = _OCC_RE.match(q.upper().replace(" ", ""))
    if m:
        und, d, cp, k = m.groups()
        return {"asset_type": "option", "symbol": q.upper().replace(" ", ""), "underlying": und,
                "expiry": datetime.strptime(d, "%y%m%d").strftime("%Y-%m-%d"),
                "option_type": "call" if cp == "C" else "put", "strike": int(k) / 1000}
    m = _HUMAN_OPT_RE.match(q)
    if m:
        und, exp, cp, k = m.groups()
        cp = cp[0].upper()
        sym = occ_symbol(und, exp, cp, float(k))
        return {"asset_type": "option", "symbol": sym, "underlying": und.upper(), "expiry": exp,
                "option_type": "call" if cp == "C" else "put", "strike": float(k)}
    m = _FX_RE.match(q)
    if m:
        from iff import config
        base, quote = m.group(1).upper(), m.group(2).upper()
        explicit = q.upper().endswith("=X") or "/" in q
        if explicit or (base in config.FX_CURRENCIES and quote in config.FX_CURRENCIES):
            if base == quote or base not in config.FX_CURRENCIES or \
                    quote not in config.FX_CURRENCIES:
                raise MarketDataError(f"Unsupported currency pair {base}/{quote}")
            return {"asset_type": "forex", "symbol": f"{base}{quote}=X", "base": base,
                    "quote": quote}
    return {"asset_type": "security", "symbol": q}


def get_option_snapshot(contract: str) -> Snapshot:
    """Snapshot for a listed option: underlying story + contract economics."""
    inst = parse_instrument(contract)
    if inst["asset_type"] != "option":
        raise MarketDataError(f"Not an option contract: {contract}")
    yf = _yf()
    und_snap = get_snapshot(inst["underlying"])
    t = yf.Ticker(inst["underlying"])
    if inst["expiry"] not in (t.options or ()):
        raise MarketDataError(f"No listed {inst['underlying']} options expiring {inst['expiry']}. "
                              f"Available: {', '.join((t.options or ())[:12])}")
    chain = t.option_chain(inst["expiry"])
    table = chain.calls if inst["option_type"] == "call" else chain.puts
    row = table[table["contractSymbol"] == inst["symbol"]]
    if row.empty:
        strikes = ", ".join(f"{s:g}" for s in table["strike"].tolist()[:40])
        raise MarketDataError(f"Strike {inst['strike']:g} not listed. Strikes: {strikes}")
    r = row.iloc[0]
    bid, ask, last = _num(r.get("bid")), _num(r.get("ask")), _num(r.get("lastPrice"))
    premium = round((bid + ask) / 2, 4) if bid and ask else (last or 0.0)
    if not premium:
        raise MarketDataError(f"No usable price for {inst['symbol']}")
    k = inst["strike"]
    breakeven = k + premium if inst["option_type"] == "call" else k - premium
    dte = (datetime.strptime(inst["expiry"], "%Y-%m-%d").date() -
           datetime.now(timezone.utc).date()).days
    snap = Snapshot.from_dict(und_snap.to_dict())
    snap.ticker = inst["symbol"]
    snap.name = (f"{und_snap.name} {inst['expiry']} ${k:g} "
                 f"{inst['option_type'].upper()}")
    snap.quote_type = "OPTION"
    snap.price = premium
    snap.extra = {
        "underlying": inst["underlying"], "underlying_price": und_snap.price,
        "option_type": inst["option_type"], "strike": k, "expiry": inst["expiry"],
        "days_to_expiry": dte, "bid": bid, "ask": ask, "last": last,
        "implied_volatility": _num(r.get("impliedVolatility")),
        "open_interest": _num(r.get("openInterest")), "volume": _num(r.get("volume")),
        "breakeven": round(breakeven, 2),
        "move_to_breakeven": (breakeven / und_snap.price - 1) if und_snap.price else None,
        "cost_per_contract": round(premium * 100, 2), "max_loss_per_contract": round(premium * 100, 2),
        "multiplier": 100,
    }
    return snap


def ccy_usd(ccy: str) -> float:
    """USD per one unit of `ccy` (live)."""
    if ccy == "USD":
        return 1.0
    px = get_last_prices([f"{ccy}USD=X"]).get(f"{ccy}USD=X")
    if not px:
        inv = get_last_prices([f"USD{ccy}=X"]).get(f"USD{ccy}=X")
        if not inv:
            raise MarketDataError(f"No USD rate for {ccy}")
        px = 1.0 / inv
    return float(px)


def get_forex_snapshot(pair: str) -> Snapshot:
    inst = parse_instrument(pair)
    if inst["asset_type"] != "forex":
        raise MarketDataError(f"Not a forex pair: {pair}")
    yf = _yf()
    hist = yf.Ticker(inst["symbol"]).history(period="5y", auto_adjust=False)
    if hist.empty:
        raise MarketDataError(f"No history for {inst['symbol']}")
    close = hist["Close"].dropna()
    rets = close.pct_change().dropna()
    now = close.index[-1]
    last_year = rets[rets.index > now - pd.Timedelta(days=366)]
    yr = close[close.index > now - pd.Timedelta(days=366)]
    return Snapshot(
        ticker=inst["symbol"], name=f"{inst['base']}/{inst['quote']}", quote_type="FOREX",
        as_of=now.to_pydatetime().isoformat(), price=round(float(close.iloc[-1]), 6),
        sector="Currencies", summary=(f"The {inst['base']}/{inst['quote']} exchange rate: how many "
                                      f"{inst['quote']} one {inst['base']} buys."),
        high_52w=float(yr.max()) if not yr.empty else None,
        low_52w=float(yr.min()) if not yr.empty else None,
        return_1y=_ann_return(close, 1), return_3y_ann=_ann_return(close, 3),
        return_5y_ann=_ann_return(close, 5),
        volatility_1y=float(last_year.std() * math.sqrt(252)) if len(last_year) > 20 else None,
        max_drawdown_5y=_max_drawdown(close),
        extra={"base": inst["base"], "quote": inst["quote"],
               "base_usd": ccy_usd(inst["base"]), "quote_usd": ccy_usd(inst["quote"])},
    )


def get_commodity_snapshot(query: str) -> Snapshot:
    """Commodity via Yahoo continuous front-month futures (e.g. GC=F gold)."""
    inst = parse_instrument(query)
    if inst["asset_type"] != "commodity":
        raise MarketDataError(f"Not a commodity: {query}")
    yf = _yf()
    t = yf.Ticker(inst["symbol"])
    hist = t.history(period="5y", auto_adjust=False)
    if hist.empty:
        raise MarketDataError(f"No price history for {inst['symbol']}")
    try:
        info = t.info or {}
    except Exception:  # noqa: BLE001
        info = {}
    close = hist["Close"].dropna()
    rets = close.pct_change().dropna()
    now = close.index[-1]
    last_year = rets[rets.index > now - pd.Timedelta(days=366)]
    yr = close[close.index > now - pd.Timedelta(days=366)]
    label = inst["label"] if inst["label"] != inst["symbol"] else \
        (info.get("shortName") or inst["symbol"])
    return Snapshot(
        ticker=inst["symbol"], name=label, quote_type="COMMODITY",
        as_of=now.to_pydatetime().isoformat(), price=round(float(close.iloc[-1]), 4),
        sector="Commodities",
        summary=(f"{label} futures (front-month contract: {info.get('shortName', 'n/a')}). "
                 f"Price is quoted in US dollars per {inst['unit']}."),
        high_52w=float(yr.max()) if not yr.empty else None,
        low_52w=float(yr.min()) if not yr.empty else None,
        return_1y=_ann_return(close, 1), return_3y_ann=_ann_return(close, 3),
        return_5y_ann=_ann_return(close, 5),
        volatility_1y=float(last_year.std() * math.sqrt(252)) if len(last_year) > 20 else None,
        max_drawdown_5y=_max_drawdown(close),
        extra={"unit": inst["unit"], "contract": info.get("shortName", ""),
               "commodity": label},
    )


def get_any_snapshot(query: str) -> Snapshot:
    """Dispatch: option, forex pair, commodity, or stock/ETF/fund by ticker or name."""
    inst = parse_instrument(query)
    if inst["asset_type"] == "commodity":
        return get_commodity_snapshot(query)
    if inst["asset_type"] == "option":
        return get_option_snapshot(inst["symbol"])
    if inst["asset_type"] == "forex":
        return get_forex_snapshot(inst["symbol"])
    return get_snapshot(query)


def manual_snapshot(symbol: str, name: str, price: float, kind: str = "stock",
                    sector: str = "", coupon: float | None = None,
                    maturity: str | None = None, summary: str = "") -> Snapshot:
    """Snapshot for instruments Yahoo can't price: individual bonds (price = % of par)
    and IPOs before they list (price = offer price)."""
    if price is None or float(price) <= 0:
        raise MarketDataError("Enter a positive price")
    qt = {"bond": "BOND", "stock": "EQUITY", "etf": "ETF"}.get(kind, "EQUITY")
    extra: dict = {"manual": True}
    if kind == "bond":
        if coupon is None or not maturity:
            raise MarketDataError("Bonds need a coupon and a maturity date")
        c = float(coupon)
        c = c / 100 if c > 1 else c                    # accept 8.5 or 0.085
        datetime.strptime(maturity, "%Y-%m-%d")
        extra.update(coupon=c, maturity=maturity, current_yield=c / (float(price) / 100))
        sector = sector or "High-yield credit"
    return Snapshot(ticker=symbol.upper().strip(), name=name or symbol.upper(), quote_type=qt,
                    as_of=datetime.now(timezone.utc).isoformat(), price=round(float(price), 4),
                    sector=sector, summary=summary, source="Manual entry", extra=extra)


def order_kwargs(snap: Snapshot) -> dict:
    """Ledger.buy() keyword args implied by a snapshot (asset type, option, fx, bond)."""
    at = asset_type_of(snap)
    x = snap.extra or {}
    out: dict = {"asset_type": at, "option": None, "fx": None, "bond": None,
                 "price_source": "manual" if x.get("manual") else "market"}
    if at == "option":
        out["option"] = {k: x[k] for k in ("underlying", "option_type", "strike", "expiry")}
    elif at == "forex":
        out["fx"] = {k: x.get(k) for k in ("base", "quote", "base_usd", "quote_usd")}
    elif at == "bond":
        out["bond"] = {"coupon": x.get("coupon"), "maturity": x.get("maturity")}
    return out


def asset_type_of(snap: Snapshot) -> str:
    qt = snap.quote_type.upper()
    if qt == "BOND":
        return "bond"
    if qt in ("COMMODITY", "FUTURE"):
        return "commodity"
    if qt == "OPTION":
        return "option"
    if qt in ("FOREX", "CURRENCY"):
        return "forex"
    if qt in ("ETF", "MUTUALFUND"):
        return "etf"
    return "stock"


def is_commodity_fund(snap: Snapshot) -> bool:
    """Commodity ETFs/funds (GLD, USO, DBC…) — Builder and Maverick only."""
    text = f"{snap.category} {snap.sector}".lower()
    return asset_type_of(snap) == "etf" and "commodit" in text
