# ──────────────────────────────────────────────────────────────────────────────
# File:     iff/config.py
# Created:  2026-12-01 04:00 UTC
# Updated:  2026-12-02 01:30 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Portfolio definitions, benchmark blends, sizing rules, brand,
#           presenter character, and filesystem paths.
# ──────────────────────────────────────────────────────────────────────────────
"""Central configuration for the Investing For Your Future (IFF) engine.

Everything that defines the *show* (portfolios, rules, look, presenter) lives
here so it stays consistent across every daily video. Override paths and keys
with environment variables; never hard-code secrets.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

# ── Channel ───────────────────────────────────────────────────────────────────
CHANNEL_NAME = "Investing For Your Future"
CHANNEL_TAGLINE = "Four $100,000 model portfolios. One new investment every day."
INCEPTION_DATE = date(2026, 12, 1)
STARTING_CAPITAL = 100_000.00

# ── Paths ─────────────────────────────────────────────────────────────────────
ROOT_DIR = Path(__file__).resolve().parent.parent
# On Render the app's persistent disk is DATA_DIR=/data; the ledger (the channel's
# track record) and renders must live there, never inside the container.
_APP_DATA = os.getenv("DATA_DIR")
DATA_DIR = Path(os.getenv("IFF_DATA_DIR") or
                (Path(_APP_DATA) / "iff" if _APP_DATA else ROOT_DIR / "data" / "iff"))
DB_PATH = Path(os.getenv("IFF_DB_PATH", DATA_DIR / "iff_ledger.db"))
OUTPUT_DIR = Path(os.getenv("IFF_OUTPUT_DIR") or
                  (Path(_APP_DATA) / "output" / "iff" if _APP_DATA else
                   ROOT_DIR / "output" / "iff"))
ASSETS_DIR = Path(os.getenv("IFF_ASSETS_DIR", ROOT_DIR / "iff" / "assets"))
QUEUE_FILE = Path(os.getenv("IFF_QUEUE_FILE", DATA_DIR / "pick_queue.txt"))

# Public website for the channel (linked from every video description).
SITE_URL = os.getenv("IFF_SITE_URL", "https://investing4thefuture.com").rstrip("/")

# ── YouTube channel & daily schedule ──────────────────────────────────────────
YOUTUBE_CHANNEL_HANDLE = os.getenv("IFF_YOUTUBE_CHANNEL", "@investingforthefuture2050")
SCHEDULE_TZ = os.getenv("IFF_SCHEDULE_TZ", "America/New_York")
# Defaults; editable in Investment Hub → Publishing (stored in the ledger DB).
SCHEDULE_DEFAULTS = {
    "enabled": False,               # master switch for the automatic daily run
    "auto_publish": False,          # upload to YouTube (False = render only)
    "privacy": "public",            # public → scheduled with publishAt; or unlisted/private
    "run_time": "16:45",            # after the US close, so prices are final
    "episode_time": "18:00",        # long-form goes live (same day)
    "short_times": ["08:00", "12:00", "15:00"],   # Shorts go live (next day if before run)
    "days": [0, 1, 2, 3, 4, 5, 6],  # Mon=0 … Sun=6
    "weekly_day": 5,                # Saturday: weekly scoreboard review
    "weekly_time": "10:00",
    "upload_captions": True,
}

# ── Standalone web app (investing4thefuture.com) ──────────────────────────────
# Public address of THIS app — used for login redirects and the YouTube OAuth
# callback (BASE_URL + /oauth/youtube/callback must be allowed in Google Cloud).
BASE_URL = os.getenv("IFF_BASE_URL", SITE_URL).rstrip("/")
YOUTUBE_CLIENT_ID = os.getenv("YOUTUBE_CLIENT_ID", "")
YOUTUBE_CLIENT_SECRET = os.getenv("YOUTUBE_CLIENT_SECRET", "")
YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/youtube.force-ssl",   # captions upload
]
YOUTUBE_URL = f"https://www.youtube.com/{os.getenv('IFF_YOUTUBE_CHANNEL', '@investingforthefuture2050')}"


def secret_key() -> str:
    """Session-signing key: IFF_SECRET_KEY / SECRET_KEY env, else a key persisted
    on the data disk (generated once)."""
    env = os.getenv("IFF_SECRET_KEY") or os.getenv("SECRET_KEY")
    if env:
        return env
    f = DATA_DIR / ".iff_secret_key"
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        if f.exists() and len(f.read_text().strip()) >= 32:
            return f.read_text().strip()
        key = os.urandom(32).hex()
        f.write_text(key)
        f.chmod(0o600)
        return key
    except OSError:
        return os.urandom(32).hex()


# ── AI ────────────────────────────────────────────────────────────────────────
CLAUDE_MODEL = os.getenv("IFF_CLAUDE_MODEL", "claude-opus-5-5")
CLAUDE_EFFORT = os.getenv("IFF_CLAUDE_EFFORT", "high")


def stamp(dt: datetime | None = None) -> str:
    """Timestamp used in every output filename: YYYY-MM-DD_HHMM (UTC)."""
    dt = dt or datetime.now(UTC)
    return dt.strftime("%Y-%m-%d_%H%M")


def stamped(name: str, ext: str, dt: datetime | None = None) -> str:
    """Build FILENAME_YYYY-MM-DD_HHMM.ext."""
    return f"{name}_{stamp(dt)}.{ext.lstrip('.')}"


# No single position may exceed this share of its portfolio (incl. add-ons).
MAX_POSITION_WEIGHT = 0.20

# ── Portfolios ────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class PortfolioSpec:
    key: str
    name: str
    short: str
    objective: str
    target_return: str            # annual, as shown on screen
    target_low: float             # annual total return, decimal
    target_high: float
    benchmark: dict               # {"SPY": weight, "AGG": weight}
    color: str
    position_weight: float        # default new-position size (fraction of NAV)
    max_position_weight: float    # cap per position incl. add-ons (MAX_POSITION_WEIGHT)
    min_positions: int = 26
    max_positions: int = 50
    sector_cap: float = 0.25
    fit_rules: dict = field(default_factory=dict)
    allowed_assets: tuple = ("stock", "etf")
    risk_limits: dict = field(default_factory=dict)
    allow_short: bool = False
    allow_commodity_funds: bool = False      # commodity ETFs/funds (GLD, USO, DBC…)


PORTFOLIOS: dict[str, PortfolioSpec] = {
    "income": PortfolioSpec(
        key="income",
        name="The Paycheck Portfolio",        # income
        short="PAYCHECK",
        objective="Reliable monthly income with lower volatility.",
        target_return="6–9% / yr, paid monthly",
        target_low=0.06,
        target_high=0.09,
        benchmark={"SPY": 0.40, "AGG": 0.60},
        color="#2BB3A3",
        position_weight=0.030,
        max_position_weight=MAX_POSITION_WEIGHT,
        fit_rules={"min_yield": 0.03, "max_beta": 1.0},
    ),
    "growth_income": PortfolioSpec(
        key="growth_income",
        name="The Compounder Portfolio",      # growth & income
        short="COMPOUNDER",
        objective="Dividend growers that compound — income today, growth tomorrow.",
        target_return="10–15% / yr",
        target_low=0.10,
        target_high=0.15,
        benchmark={"SPY": 0.60, "AGG": 0.40},
        color="#F2B33D",
        position_weight=0.030,
        max_position_weight=MAX_POSITION_WEIGHT,
        fit_rules={"min_yield": 0.008, "max_yield": 0.04, "min_growth": 0.04},
    ),
    "growth": PortfolioSpec(
        key="growth",
        name="The Builder Portfolio",         # growth
        short="BUILDER",
        objective="Long-term capital appreciation from fast-growing businesses.",
        target_return="15%+ / yr",
        target_low=0.15,
        target_high=0.25,
        benchmark={"SPY": 0.90, "AGG": 0.10},
        color="#6C8CFF",
        position_weight=0.030,
        max_position_weight=MAX_POSITION_WEIGHT,
        fit_rules={"min_growth": 0.10, "max_yield": 0.02},
        allow_commodity_funds=True,          # e.g. GLD as a growth diversifier
    ),
    "aggressive": PortfolioSpec(
        key="aggressive",
        name="The Maverick Portfolio",        # aggressive growth
        short="MAVERICK",
        objective=("High-conviction growth plus short sales, IPOs, defined-risk options, "
                   "currency pairs, high-yield bonds and special situations."),
        target_return="20%+ / yr",
        target_low=0.20,
        target_high=0.40,
        benchmark={"SPY": 1.00, "AGG": 0.00},
        color="#FF6B4A",
        position_weight=0.030,
        max_position_weight=MAX_POSITION_WEIGHT,
        sector_cap=0.35,
        fit_rules={"min_growth": 0.20, "max_yield": 0.015, "min_beta": 1.2},
        allowed_assets=("stock", "etf", "option", "forex", "bond", "commodity"),
        allow_short=True,
        allow_commodity_funds=True,
        risk_limits={
            # Options: LONG calls/puts only (max loss = premium paid).
            "option_position_max": 0.10,     # premium per position, of NAV
            "option_suggest": 0.02,          # default size offered on the trade ticket
            "option_total_max": 0.25,        # all option premium at cost, of NAV
            "option_min_days": 21,           # no lottery tickets expiring < 3 weeks
            # Forex: any major pair incl. crosses, margin account up to 10:1.
            # margin (cash set aside) = notional / leverage; P&L and carry on full notional.
            "forex_max_leverage": 10.0,
            "forex_margin_max": 0.10,        # margin per pair, of NAV
            "forex_position_max": 1.00,      # notional per pair, of NAV (10% margin × 10:1)
            "forex_suggest": 0.03,           # default margin offered on the trade ticket
            "forex_total_max": 1.00,         # gross FX notional, of NAV
            "forex_stop_out": 0.50,          # auto-close when 50% of the margin is lost
            # Short sales (stocks/ETFs): proceeds held as cash, borrow fee accrues daily.
            "short_position_max": 0.10,      # per short, of NAV, at entry
            "short_suggest": 0.03,
            "short_total_max": 0.25,         # gross short exposure, marked daily
            # High-yield bonds (individual issues, manual or market priced).
            "bond_position_max": 0.10,
            "bond_suggest": 0.05,
            "bond_total_max": 0.30,
            # Commodities (front-month futures prices; long or short), margin up to 5:1.
            # Futures: Maverick ONLY. Commodity ETFs: Builder + Maverick.
            "commodity_max_leverage": 5.0,
            "commodity_margin_max": 0.03,    # margin per commodity, of NAV
            "commodity_position_max": 0.15,  # notional per commodity, of NAV
            "commodity_total_max": 0.40,     # gross commodity notional, of NAV
            "ipo_position_max": 0.03,
            "special_situation_max": 0.10,
            "special_situation_suggest": 0.03,
        },
    ),
}

# Friendly names accepted anywhere a portfolio key is (CLI -p, queue file).
PORTFOLIO_ALIASES = {"paycheck": "income", "compounder": "growth_income",
                     "builder": "growth", "maverick": "aggressive"}


def portfolio_key(name: str) -> str:
    """Resolve a portfolio key or friendly name ('maverick' → 'aggressive')."""
    k = (name or "").strip().lower().replace("the ", "").replace(" portfolio", "")
    k = PORTFOLIO_ALIASES.get(k, k)
    if k not in PORTFOLIOS:
        raise KeyError(f"Unknown portfolio {name!r}. Use one of: "
                       f"{', '.join(list(PORTFOLIO_ALIASES) + list(PORTFOLIOS))}")
    return k


BENCHMARKS = {
    "SPY": {"name": "S&P 500 (SPY)", "color": "#9AA5B1"},
    "AGG": {"name": "US Aggregate Bond (AGG)", "color": "#C77DFF"},
}

# Annual policy/short-term interest rates used for FX carry (decimal).
# APPROXIMATE DEFAULTS — verify and update with `python -m iff fx-rates set AUD 0.036`
# (overrides are stored in the ledger DB with a timestamp and shown on every report).
FX_POLICY_RATES = {
    "USD": 0.0375, "EUR": 0.0200, "JPY": 0.0075, "GBP": 0.0375, "AUD": 0.0360,
    "NZD": 0.0250, "CAD": 0.0225, "CHF": 0.0000, "CNY": 0.0300, "HKD": 0.0400,
    "SGD": 0.0200, "SEK": 0.0175, "NOK": 0.0400, "DKK": 0.0175, "MXN": 0.0700,
    "ZAR": 0.0675, "BRL": 0.1400, "INR": 0.0550, "KRW": 0.0250, "PLN": 0.0450,
    "TRY": 0.3800,
}
FX_CURRENCIES = set(FX_POLICY_RATES) | {"CNH", "HUF", "CZK", "ILS", "THB", "TWD"}
DEFAULT_BORROW_RATE = float(os.getenv("IFF_BORROW_RATE", "0.005"))   # 0.5%/yr general collateral

# Commodities: friendly name → Yahoo continuous front-month futures symbol, unit.
COMMODITIES = {
    "gold": ("GC=F", "troy oz"), "silver": ("SI=F", "troy oz"),
    "platinum": ("PL=F", "troy oz"), "palladium": ("PA=F", "troy oz"),
    "copper": ("HG=F", "lb"), "crude oil": ("CL=F", "barrel"), "oil": ("CL=F", "barrel"),
    "wti": ("CL=F", "barrel"), "brent": ("BZ=F", "barrel"),
    "natural gas": ("NG=F", "MMBtu"), "gasoline": ("RB=F", "gallon"),
    "heating oil": ("HO=F", "gallon"), "corn": ("ZC=F", "bushel (¢)"),
    "wheat": ("ZW=F", "bushel (¢)"), "soybeans": ("ZS=F", "bushel (¢)"),
    "coffee": ("KC=F", "lb (¢)"), "sugar": ("SB=F", "lb (¢)"), "cocoa": ("CC=F", "metric ton"),
    "cotton": ("CT=F", "lb (¢)"), "live cattle": ("LE=F", "lb (¢)"),
    "lean hogs": ("HE=F", "lb (¢)"),
}

FRACTIONAL_SHARES = os.getenv("IFF_FRACTIONAL_SHARES", "1") == "1"
CASH_TICKER = "^IRX"  # 13-week T-bill yield; uninvested cash accrues at this rate

# ── Brand ─────────────────────────────────────────────────────────────────────
BRAND = {
    "bg": "#0B1F3A",          # deep navy
    "bg2": "#132E52",
    "panel": "#183A66",
    "text": "#F5F7FA",
    "muted": "#A9B7C9",
    "gold": "#D4A73C",
    "up": "#2EB67D",
    "down": "#E5484D",
    "font_regular": "DejaVuSans.ttf",
    "font_bold": "DejaVuSans-Bold.ttf",
}

# ── Presenter (the AI character) ──────────────────────────────────────────────
PRESENTER = {
    "name": "Avery Stone",
    "title": "Your Long-Term Investing Guide",
    "voice": os.getenv("IFF_VOICE", "en-US-AndrewNeural"),
    "voice_rate": os.getenv("IFF_VOICE_RATE", "+0%"),
    "look": (
        "Warm, composed presenter in their late 30s, navy blazer over an "
        "open-collar white shirt, small gold lapel pin shaped like a sapling, "
        "seated at a walnut desk with a soft-lit city skyline behind them."
    ),
    "personality": (
        "Calm, honest, plain-spoken. A patient teacher who tells the story "
        "behind the business before the numbers. Never hypes, never promises. "
        "Admits risks openly. Talks to one viewer, not a crowd."
    ),
    "signature_open": "Welcome back to Investing For Your Future. I'm Avery Stone.",
    "signature_close": "Plant it today, harvest it tomorrow. I'll see you on the next pick.",
    "rules": [
        "Tell a story first — a moment, a founder, a turning point — then the business.",
        "Use only the numbers in the FACT SHEET. Never invent figures.",
        "Explain every metric in one plain-English sentence.",
        "Always give the bear case as seriously as the bull case.",
        "Never say 'guaranteed', 'can't lose', 'to the moon', or give personal advice.",
        "Speak in short sentences. Write for the ear, not the eye.",
    ],
    # Optional lip-sync avatar backend (see iff/presenter.py)
    "avatar_backend": os.getenv("IFF_AVATAR_BACKEND", "card"),   # card | heygen
    "heygen_avatar_id": os.getenv("HEYGEN_AVATAR_ID", ""),
    "heygen_voice_id": os.getenv("HEYGEN_VOICE_ID", ""),
}

# ── Show format (segment order for the daily long-form video) ─────────────────
SEGMENTS = [
    ("cold_open", "The Story"),
    ("business", "The Business"),
    ("numbers", "The Numbers"),
    ("bull_bear", "Bull vs. Bear"),
    ("decision", "The Decision"),
    ("scoreboard", "The Scoreboard"),
    ("close", "Until Tomorrow"),
]

TARGET_LONG_WORDS = (1250, 1650)   # ≈ 8.5–11 min at ~150 wpm (mid-roll ads at 8:00+)
TARGET_SHORT_WORDS = (95, 135)     # ≈ 40–55 s

# ── Compliance ────────────────────────────────────────────────────────────────
CHANNEL_MISSION = "This channel exists to teach people how to invest for the long term."
DISCLAIMER_SPOKEN = (
    "Important: this video is for educational purposes only. Investing For Your Future "
    "teaches people how to invest for the long term. These are model portfolios, not "
    "financial advice or a recommendation to buy or sell anything. Do your own research, "
    "and talk to a licensed professional before you invest."
)
DISCLAIMER_SHORT_SPOKEN = ("For education only, not financial advice. "
                           "We teach long-term investing.")
DISCLAIMER_ONSCREEN = "EDUCATIONAL PURPOSES ONLY · NOT FINANCIAL ADVICE · MODEL PORTFOLIOS"
DISCLAIMER_TEXT = (
    "DISCLAIMER: This video is for EDUCATIONAL PURPOSES ONLY. Investing For Your Future "
    "exists to teach people how to invest for the long term, using model portfolios. Nothing here is investment, "
    "tax, or legal advice, or a recommendation to buy or sell any security. "
    "Model portfolio results are hypothetical, do not reflect actual trading "
    "costs or taxes, and past performance does not guarantee future results. "
    "Short sales, leverage (forex and commodities), options, IPOs and high-yield bonds in "
    "the Maverick (aggressive growth) model portfolio carry high risk, including losses greater than "
    "the amount invested; they are shown to teach how these instruments work, not as a "
    "suggestion to use them. "
    "All investing involves risk, including loss of principal. Market data via "
    "Yahoo Finance and may be delayed or contain errors. The presenter is an "
    "AI-generated character; scripts are AI-assisted and human-reviewed."
)
BANNED_PHRASES = [
    "guaranteed", "guarantee", "can't lose", "cannot lose", "risk-free", "risk free",
    "to the moon", "sure thing", "you should buy", "you must buy", "get rich",
]
