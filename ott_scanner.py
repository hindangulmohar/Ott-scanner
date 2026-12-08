#!/usr/bin/env python3
"""
Ott-scanner: major-move scanner for the top N USDT perpetuals (OKX by default).

Feed is switchable in config: "feed": "okx" reads USDT-margined perpetual futures,
"feed": "binance" reads Binance spot. Binance's futures API refuses requests from
GitHub's servers, so perps come from OKX, which is public and needs no key.

Runs on 30-minute closed candles with a 4h trend filter, three entry engines:
  breakout   - 20-bar range break with volume and ADX confirmation
  ema_cross  - fresh EMA9/EMA20 cross on Close with volume and trend agreement
               (score only; it no longer opens trades of its own)
  momentum   - volume spike + price momentum, the faster earlier catch
Never acts on a forming candle, never emits buy-then-sell for the same pair a bar
apart, and pushes each signal to Telegram with entry / stop / 1:3 target.
Every time in the message is India Standard Time.

Loss-aware mute: after a run of stopped setups it stops handing out new alerts
rather than feeding a losing streak. Judged on 45 days / 535 real signals first,
and only switched on because total R improved (+133R -> +236R).

Standard library only. Public market data, no API keys.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))


def ist_str(ms: int | None = None, fmt: str = "%d %b %H:%M") -> str:
    """Format a millisecond timestamp in India Standard Time."""
    if ms is None:
        ms = int(time.time() * 1000)
    return datetime.fromtimestamp(ms / 1000, IST).strftime(fmt) + " IST"


INTERVAL_MINUTES = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60,
                    "2h": 120, "4h": 240, "6h": 360, "8h": 480, "12h": 720, "1d": 1440}


def interval_ms(interval: str) -> int:
    return INTERVAL_MINUTES.get(interval, 60) * 60_000

DEFAULT_BASE = "https://data-api.binance.vision"  # public market data mirror, no API key
OKX_BASE = "https://www.okx.com"                 # USDT-margined perpetuals, public data, no key
OKX_BAR = {"1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "1H",
           "2h": "2H", "4h": "4H", "6h": "6H", "8h": "8H", "12h": "12H", "1d": "1D"}
OKX_STOCK_PERPS = {"SOXL", "TSLA", "NVDA", "AAPL", "MSFT", "META", "GOOGL", "AMZN",
                   "SPY", "QQQ", "COIN", "MSTR", "PLTR", "CRCL", "HOOD", "INTC"}

# Which market the scanner reads. "okx" = USDT perpetual futures (what you trade),
# "binance" = Binance spot. Switched by config["feed"].
FEED = {"name": "okx", "base": DEFAULT_BASE, "okx": OKX_BASE}
SPREADS = {}  # symbol -> bid-ask spread in %, filled while building the universe


def set_feed(cfg: dict) -> None:
    """Point every data function at the configured venue."""
    FEED["name"] = (cfg.get("feed") or "okx").lower()
    FEED["base"] = cfg.get("base_url") or DEFAULT_BASE
    FEED["okx"] = cfg.get("okx_base") or OKX_BASE
STABLE_BASES = {
    "USDT", "USDC", "BUSD", "FDUSD", "TUSD", "DAI", "USDP", "EUR", "GBP", "AEUR",
    "USD", "RLUSD", "RWUSD", "USTC", "GHO", "USDY", "U", "TRY", "BRL",
    "PAXG", "XAUT", "USD1", "USDE", "BFUSD",
}
LEVERAGED_MARKERS = ("UP", "DOWN", "BULL", "BEAR", "3L", "3S", "5L", "5S")

DEFAULT_CONFIG = {
    "feed": "okx",                 # okx = USDT perpetuals, binance = spot
    "base_url": DEFAULT_BASE,
    "okx_base": OKX_BASE,
    "universe_size": 200,
    "signal_interval": "30m",  # the candle a signal fires on
    "trend_interval": "4h",    # higher-timeframe filter
    "min_quote_volume": 2_500_000,  # ignore pairs under $2.5M daily volume
    "donchian_bars": 14,           # 14 beats 20 in the 40-day replay
    "strong_close_min": 0.7,       # close must sit in the top 30% of the candle (long)
    "extension_ema": 9,
    "extension_atr": 1.2,          # further than this from EMA9 costs score
    "extension_penalty": 10.0,
    "fresh_break_bonus": 12.0,
    "stale_break_penalty": 6.0,
    "volume_multiple": 2.0,
    "volume_lookback": 20,
    "adx_min": 24.0,
    "adx_len": 14,
    "atr_len": 14,
    "stop_atr": 1.5,
    "reward_risk": 3.0,
    "ema_fast": 50,
    "ema_slow": 200,
    "ema_cross_enabled": True,
    "ema_cross_fast": 9,
    "ema_cross_slow": 20,
    "ema_cross_mode": "score",  # score | confirm | off
    "ema_cross_fresh_bars": 4,
    "ema_cross_weight": 18,        # freshness now matters more than before
    "ema_cross_entry": False,   # OFF: measured as an entry it lost money (see header)
    "ema_cross_entry_volume": 1.5,
    "ema_cross_entry_adx": 20.0,
    # Z-score: how stretched price is vs its own mean, in standard deviations.
    # Computed on the signal timeframe and shown on every alert. A reject is off
    # by default; set zscore_reject (e.g. 2.1) to drop signals already that many
    # sigma extended in the trade's direction.
    "zscore_len": 75,
    "zscore_show": True,
    "zscore_reject": 0.0,
    "momentum_entry": True,
    "momentum_volume_multiple": 2.8,
    "momentum_change_1": 1.8,       # % move in the signal candle
    "momentum_change_3": 3.5,       # % move over the last 3 candles
    "momentum_max_change_1": 12.0,  # skip candles already extended (no chasing)
    "momentum_adx_min": 20.0,
    "momentum_stop_fraction": 0.7,  # stop = this share of the 8-bar swing
    "momentum_max_stop_atr": 2.5,   # never risk more than this many ATR
    "score_floor": 72,
    "min_history_bars": 400,      # 30m candles a pair needs before it may signal (~8 days)
    "chase_max_move_pct": 2.0,    # skip if the trigger candle itself moved more than this
    "chase_max_range_atr": 2.5,   # skip if its high-low range is more than this many ATR
    "cooldown_bars": 8,
    "same_side_bars": 24,
    "heartbeat_hours": 6,  # 'scanner alive' note; 0 turns it off
    "partial_at_r": 2.0,
    "leverage_used": 10,
    "workers": 8,
    "state_file": "state.json",
    # chart picture sent with each alert (needs matplotlib in the workflow)
    "send_charts": True,
    "chart_bars": 120,
    # follow-up notes: did the setup fill, hit target, stop, or die?
    "follow_ups": True,
    "entry_ttl_bars": 16,     # candles a printed entry stays alive before it expires
    "open_ttl_bars": 48,      # candles an open trade may run before it is closed at market
    "max_spread_pct": 0.15,   # skip pairs whose bid-ask is wider than this
    # Loss-aware mute. Measured on 45 days of live-logic signals (535 trades):
    # baseline +133R, worst run 38 stops in a row; with the mute +236R, worst run
    # 10, and it held in both halves of the window. Gates new alerts only - the
    # heartbeat, follow-ups and digest are untouched.
    "mute_pair_stops": 2,     # stopped setups in one pair ...
    "mute_pair_hours": 12,    # ... inside quiet_hours -> that pair rests this long
    "quiet_stops": 6,         # stopped setups book-wide ...
    "quiet_hours": 24,        # ... inside this window -> no new alerts till next digest
}


def tg_token() -> str | None:
    """Telegram bot token: TG_TOKEN first, then TELEGRAM_BOT_TOKEN."""
    return os.environ.get("TG_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN")


def tg_chat() -> str | None:
    """Telegram chat id: TG_CHAT_ID first, then TELEGRAM_CHAT_ID."""
    return os.environ.get("TG_CHAT_ID") or os.environ.get("TELEGRAM_CHAT_ID")


# ----------------------------------------------------------------------------- http


def http_json(url: str, tries: int = 4, pause: float = 2.0):
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "major-move-scanner/1.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (418, 429):
                time.sleep(min(60, 5 * (attempt + 1)))
                continue
            raise
        except Exception as e:  # transient network
            last = e
            time.sleep(pause * (attempt + 1))
    raise RuntimeError("GET failed: %s: %s" % (url, last))


def okx_inst(symbol: str) -> str:
    """BTCUSDT -> BTC-USDT-SWAP."""
    if symbol.endswith("-USDT-SWAP"):
        return symbol
    return symbol[:-4] + "-USDT-SWAP" if symbol.endswith("USDT") else symbol


def okx_klines(base: str, symbol: str, interval: str, limit: int = 500):
    """OKX candles, oldest first, in the same shape the Binance reader returns.

    OKX caps a page at 300 candles, so long windows are paged backwards with
    `after`. Taker buy volume is not published per candle there, so the flow line
    reads "no data" on this feed instead of guessing.
    """
    inst = okx_inst(symbol)
    bar = OKX_BAR.get(interval, "30m")
    want = max(1, int(limit or 300))
    pages = []
    after = None
    while sum(len(p) for p in pages) < want:
        q = {"instId": inst, "bar": bar,
             "limit": str(min(300, want - sum(len(p) for p in pages)))}
        if after:
            q["after"] = str(after)
        d = http_json(base + "/api/v5/market/candles?" + urllib.parse.urlencode(q))
        data = d.get("data") or []
        if not data:
            break
        pages.append(data)
        after = int(data[-1][0])
        if len(data) < 300:
            break
    rows = sorted((k for page in pages for k in page), key=lambda k: int(k[0]))[-want:]
    step = interval_ms(interval)
    out = []
    for k in rows:
        ts = int(k[0])
        out.append({
            "open_time": ts,
            "open": float(k[1]),
            "high": float(k[2]),
            "low": float(k[3]),
            "close": float(k[4]),
            "volume": float(k[5]),
            "quote_volume": float(k[7] or 0),
            "taker_buy_quote": 0.0,
            "close_time": ts + step - 1,
        })
    return out


def okx_universe(base: str, size: int, min_quote_volume: float = 0.0):
    """Top USDT perpetuals by 24h turnover, live contracts only."""
    info = http_json(base + "/api/v5/public/instruments?instType=SWAP")
    # instCategory: "1" crypto, "3" tokenised stocks / pre-IPO, "4" commodities.
    live = {i["instId"] for i in info.get("data", [])
            if i.get("state") == "live" and i.get("instCategory", "1") == "1"}
    tick = http_json(base + "/api/v5/market/tickers?instType=SWAP")
    rows = []
    for t in tick.get("data", []):
        inst = t.get("instId", "")
        if inst not in live or not inst.endswith("-USDT-SWAP"):
            continue
        asset = inst.split("-")[0]
        if asset in STABLE_BASES or asset in OKX_STOCK_PERPS:
            continue
        if any(asset.endswith(m) for m in LEVERAGED_MARKERS):
            continue
        try:
            qv = float(t.get("volCcy24h") or 0) * float(t.get("last") or 0)
        except (TypeError, ValueError):
            continue
        try:
            bid, ask = float(t.get("bidPx") or 0), float(t.get("askPx") or 0)
            if bid > 0 and ask > 0:
                SPREADS[asset + "USDT"] = (ask - bid) / ((ask + bid) / 2) * 100.0
        except (TypeError, ValueError):
            pass
        if qv > 0 and qv >= min_quote_volume:
            rows.append((asset + "USDT", qv))
    rows.sort(key=lambda r: r[1], reverse=True)
    return [r[0] for r in rows[:size]]


def klines(base: str, symbol: str, interval: str, limit: int = 500, start_ms: int | None = None):
    if FEED["name"] == "okx":
        return okx_klines(FEED["okx"], symbol, interval, limit)
    q = {"symbol": symbol, "interval": interval, "limit": limit}
    if start_ms:
        q["startTime"] = start_ms
    url = base + "/api/v3/klines?" + urllib.parse.urlencode(q)
    raw = http_json(url)
    return [
        {
            "open_time": int(k[0]),
            "open": float(k[1]),
            "high": float(k[2]),
            "low": float(k[3]),
            "close": float(k[4]),
            "volume": float(k[5]),
            "quote_volume": float(k[7]),
            "taker_buy_quote": float(k[10]),
            "close_time": int(k[6]),
        }
        for k in raw
    ]


def closed(candles, now_ms: int | None = None):
    """Drop the still-forming candle."""
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    return [c for c in candles if c["close_time"] < now_ms]


def taker_flow(bar: dict):
    """Taker buy / sell quote volume on one candle. >1 buyers aggressive, <1 sellers aggressive."""
    qv = bar.get("quote_volume") or 0.0
    buy = bar.get("taker_buy_quote") or 0.0
    sell = qv - buy
    if qv <= 0 or buy <= 0 or sell <= 0:
        return None
    return buy / sell


def flow_verdict(ratio: float, side: str) -> str:
    """confirms / against / balanced, from a taker buy-to-sell ratio."""
    if abs(ratio - 1.0) <= 0.05:
        return "balanced"
    buyers = ratio > 1.0
    return "confirms" if (side == "LONG") == buyers else "against"


def flow_read(bar: dict, side: str):
    """(ratio, verdict) where verdict is confirms / against / flat."""
    r = taker_flow(bar)
    if r is None:
        return None, "no data"
    return r, flow_verdict(r, side)


def okx_taker_flow(asset: str, close_time_ms: int, interval: str, side: str, base: str):
    """Taker buy/sell ratio for one candle, from OKX's public taker-volume stat.

    OKX publishes no taker split inside a candle, but it does publish bought and
    sold volume in 5-minute buckets per currency across its contracts. Summing the
    buckets that cover the signal candle gives the same buy/sell ratio the spot
    feed used to. Only six hours of it are served, and it is not per-instrument,
    so the line is informational: recorded on the alert, never used to filter.
    Returns (ratio, verdict) or (None, "no data") on any failure.
    """
    level = interval_ms(interval)
    hi = close_time_ms + 1
    lo = hi - level
    q = {"ccy": asset, "instType": "CONTRACTS", "granularity": "5m"}
    url = base + "/api/v5/rubik/stat/taker-volume?" + urllib.parse.urlencode(q)
    rows = None
    for attempt in range(3):
        try:
            rows = http_json(url, tries=1, pause=0.5).get("data") or []
            break
        except urllib.error.HTTPError as e:
            if e.code in (418, 429):
                time.sleep(2.0 * (attempt + 1))
                continue
            return None, "no data"
        except Exception:
            return None, "no data"
    if not rows:
        return None, "no data"
    buckets = [r for r in rows if lo <= int(r[0]) < hi]
    if len(buckets) < 4:  # a partial read is not worth a number
        return None, "no data"
    sell = sum(float(r[1]) for r in buckets)
    buy = sum(float(r[2]) for r in buckets)
    if sell <= 0 or buy <= 0:
        return None, "no data"
    ratio = buy / sell
    return ratio, flow_verdict(ratio, side)


# ----------------------------------------------------------------------- indicators


def ema(values, n: int):
    out = [None] * len(values)
    if len(values) < n:
        return out
    k = 2.0 / (n + 1)
    prev = sum(values[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(values)):
        prev = values[i] * k + prev * (1 - k)
        out[i] = prev
    return out


def atr(candles, n: int = 14):
    trs = []
    for i, c in enumerate(candles):
        if i == 0:
            trs.append(c["high"] - c["low"])
        else:
            pc = candles[i - 1]["close"]
            trs.append(max(c["high"] - c["low"], abs(c["high"] - pc), abs(c["low"] - pc)))
    out = [None] * len(candles)
    if len(trs) < n:
        return out
    prev = sum(trs[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(trs)):
        prev = (prev * (n - 1) + trs[i]) / n
        out[i] = prev
    return out


def adx_series(candles, n: int = 14):
    m = len(candles)
    out = [None] * m
    if m < n * 2 + 1:
        return out
    plus_dm = [0.0]
    minus_dm = [0.0]
    trs = [candles[0]["high"] - candles[0]["low"]]
    for i in range(1, m):
        up = candles[i]["high"] - candles[i - 1]["high"]
        dn = candles[i - 1]["low"] - candles[i]["low"]
        plus_dm.append(up if (up > dn and up > 0) else 0.0)
        minus_dm.append(dn if (dn > up and dn > 0) else 0.0)
        pc = candles[i - 1]["close"]
        trs.append(max(candles[i]["high"] - candles[i]["low"],
                       abs(candles[i]["high"] - pc), abs(candles[i]["low"] - pc)))

    def wilder(xs):
        s = [None] * m
        prev = sum(xs[1:n + 1]) / n
        s[n] = prev
        for i in range(n + 1, m):
            prev = (prev * (n - 1) + xs[i]) / n
            s[i] = prev
        return s

    tr_s, p_s, m_s = wilder(trs), wilder(plus_dm), wilder(minus_dm)
    dx = [None] * m
    for i in range(m):
        if tr_s[i] and p_s[i] is not None and m_s[i] is not None and tr_s[i] > 0:
            pdi = 100 * p_s[i] / tr_s[i]
            mdi = 100 * m_s[i] / tr_s[i]
            if pdi + mdi > 0:
                dx[i] = 100 * abs(pdi - mdi) / (pdi + mdi)
    start = next((i for i in range(m) if dx[i] is not None), None)
    if start is None or start + n > m:
        return out
    window = [dx[i] for i in range(start, start + n) if dx[i] is not None]
    if len(window) < n:
        return out
    prev = sum(window) / n
    out[start + n - 1] = prev
    for i in range(start + n, m):
        if dx[i] is None:
            continue
        prev = (prev * (n - 1) + dx[i]) / n
        out[i] = prev
    return out


def ema_cross_state(closes, fast_n: int, slow_n: int, i: int | None = None):
    """EMA(fast) vs EMA(slow) on closes, like a platform's EMA Cross (9, 20) on Close.

    Returns None when there is not enough history, else:
      fast, slow        the two EMA values at bar i
      trend             "bull" (fast above slow) or "bear"
      bars_since_cross  0 on the bar the cross printed, 1 on the next, ...
      gap_pct           (fast - slow) / slow * 100
    """
    if i is None:
        i = len(closes) - 1
    if i < 0 or len(closes) < slow_n + 2 or i < slow_n:
        return None
    ef = ema(closes, fast_n)
    es = ema(closes, slow_n)
    if ef[i] is None or es[i] is None:
        return None
    fast, slow = ef[i], es[i]
    trend = "bull" if fast > slow else "bear"
    since = 0
    j = i
    while j - 1 >= 0 and ef[j - 1] is not None and es[j - 1] is not None:
        prev_trend = "bull" if ef[j - 1] > es[j - 1] else "bear"
        if prev_trend != trend:
            break
        since += 1
        j -= 1
    return {
        "fast": fast,
        "slow": slow,
        "trend": trend,
        "bars_since_cross": since,
        "gap_pct": (fast - slow) / slow * 100 if slow else 0.0,
    }


def rolling_max(values, n: int, i: int):
    return None if i - n < 0 else max(values[i - n:i])


def rolling_min(values, n: int, i: int):
    return None if i - n < 0 else min(values[i - n:i])


def close_position(bar) -> float:
    """Where the candle closed inside its own range: 0 = at the low, 1 = at the high."""
    rng = bar["high"] - bar["low"]
    return 0.5 if rng <= 0 else (bar["close"] - bar["low"]) / rng


def strong_close(bar, side: str, cfg: dict) -> bool:
    """Reject weak closes: a real breakout candle finishes near its extreme."""
    pos = close_position(bar)
    if side == "LONG":
        return pos >= cfg["strong_close_min"]
    return pos <= 1.0 - cfg["strong_close_min"]


def extension_score(close: float, closes, i: int, atr_value, cfg: dict):
    """How far price sits from the EMA as a multiple of ATR, and the score cost."""
    n = int(cfg.get("extension_ema", 9))
    if atr_value is None or atr_value <= 0 or i < n:
        return None, 0.0
    e = ema(closes, n)[i]
    if e is None:
        return None, 0.0
    ext = abs(close - e) / atr_value
    limit = float(cfg.get("extension_atr", 1.2))
    if ext <= limit:
        return ext, 0.0
    cost = min(float(cfg.get("extension_penalty", 10.0)), (ext - limit) * 8.0)
    return ext, cost


# ------------------------------------------------------------------------- strategy


def zscore_at(closes, i: int, n: int = 75):
    """(close - SMA(n)) / stdev(n) on the signal timeframe, population stdev.

    The same maths as a Z-Score indicator on the chart: how many standard
    deviations price sits from its own n-bar mean. None until there is history.
    """
    if n <= 1 or i < n - 1 or i >= len(closes):
        return None
    window = closes[i - n + 1:i + 1]
    mean = sum(window) / n
    var = sum((x - mean) ** 2 for x in window) / n
    sd = var ** 0.5
    if sd <= 0:
        return None
    return (closes[i] - mean) / sd


def zscore_line(sig: dict, cfg: dict):
    """One alert line describing how stretched the pair was at the signal."""
    if not cfg.get("zscore_show", True):
        return None
    z = sig.get("z")
    if z is None:
        return None
    side = sig["side"]
    stretched = (side == "LONG" and z >= 2.0) or (side == "SHORT" and z <= -2.0)
    lagging = (side == "LONG" and z <= -1.0) or (side == "SHORT" and z >= 1.0)
    if stretched:
        verdict = "already stretched - late entry risk"
    elif lagging:
        verdict = "not stretched - room left"
    else:
        verdict = "near its mean"
    return "z       %+.2f sigma  (%d bars, %s) %s" % (
        z, int(cfg.get("zscore_len", 75)), cfg["signal_interval"], verdict)


def has_history(c1h, c4h, cfg: dict) -> bool:
    """Enough 30m bars for the pair to be worth looking at (skips fresh listings)."""
    need = max(cfg["ema_slow"] + 5, int(cfg.get("min_history_bars", 0)))
    return len(c1h) >= need and len(c4h) >= cfg["ema_slow"] + 5


def chase_block(c1h, i: int, cfg: dict):
    """Reject entries taken at the end of a vertical move - the top of a spike.

    Measured over 19 days of live data: without this, 27% wins and +0.08R a trade;
    with it, 34% wins and +0.38R a trade, on a third of the signals.
    """
    if i < 1:
        return None
    bar = c1h[i]
    prev = c1h[i - 1]["close"]
    if prev <= 0:
        return None
    move = abs(bar["close"] - prev) / prev * 100.0
    if move > float(cfg.get("chase_max_move_pct", 2.0)):
        return "trigger candle already moved %.1f%%" % move
    a = atr(c1h, cfg["atr_len"])[i]
    if a and a > 0:
        rng = (bar["high"] - bar["low"]) / a
        if rng > float(cfg.get("chase_max_range_atr", 2.5)):
            return "trigger candle range %.1f ATR" % rng
    return None


def signal_at(c1h, c4h, i: int, cfg: dict):
    """Evaluate closed 1h bar i against the 4h series. Returns a signal dict or None."""
    dc = cfg["donchian_bars"]
    vlb = cfg["volume_lookback"]
    if i < max(dc, vlb, cfg["ema_slow"] + 1, 30):
        return None

    bar = c1h[i]
    close = bar["close"]

    regime_bars = [c for c in c4h if c["close_time"] <= bar["close_time"]]
    if len(regime_bars) < cfg["ema_slow"] + 1:
        return None
    closes4 = [c["close"] for c in regime_bars]
    ef, es = ema(closes4, cfg["ema_fast"]), ema(closes4, cfg["ema_slow"])
    if ef[-1] is None or es[-1] is None:
        return None
    regime = "up" if ef[-1] > es[-1] else "down"
    regime_strength = abs(ef[-1] - es[-1]) / es[-1]

    highs = [c["high"] for c in c1h]
    lows = [c["low"] for c in c1h]
    vols = [c["volume"] for c in c1h]
    closes = [c["close"] for c in c1h]

    hh = rolling_max(highs, dc, i)
    ll = rolling_min(lows, dc, i)
    if hh is None or ll is None:
        return None

    a = atr(c1h, cfg["atr_len"])[i]
    ax = adx_series(c1h, cfg["adx_len"])[i]
    if a is None or a <= 0 or ax is None:
        return None

    vol_avg = sum(vols[i - vlb:i]) / vlb
    vol_mult = bar["volume"] / vol_avg if vol_avg > 0 else 0.0

    side = None
    if regime == "up" and close > hh:
        side = "LONG"
    elif regime == "down" and close < ll:
        side = "SHORT"
    if side is None:
        return None

    # EMA fast/slow cross (platform default: EMA Cross 9/20 on Close).
    xc = None
    if cfg.get("ema_cross_enabled", True):
        xc = ema_cross_state(closes, cfg["ema_cross_fast"], cfg["ema_cross_slow"], i)
        if xc is None:
            return None
        cross_mode = cfg.get("ema_cross_mode", "confirm")
        if cross_mode == "confirm":
            if side == "LONG" and xc["trend"] != "bull":
                return None
            if side == "SHORT" and xc["trend"] != "bear":
                return None

    if vol_mult < cfg["volume_multiple"]:
        return None
    if ax < cfg["adx_min"]:
        return None
    if not strong_close(bar, side, cfg):
        return None

    score = 0.0
    reasons = []
    score += min(25.0, (vol_mult - 1.0) * 25.0)
    reasons.append("volume %.1fx avg" % vol_mult)
    score += min(25.0, max(0.0, (ax - cfg["adx_min"]) * 1.2))
    reasons.append("ADX %.0f" % ax)
    breakout_atr = (close - hh) / a if side == "LONG" else (ll - close) / a
    score += min(20.0, max(0.0, breakout_atr * 20.0))
    reasons.append("breakout %.2f ATR past the %d-bar range" % (breakout_atr, dc))
    pre_range = None
    if i - 1 - dc >= 0:
        pre_range = max(highs[i - 1 - dc:i - 1]) - min(lows[i - 1 - dc:i - 1])
    if pre_range and pre_range > 0:
        squeeze = 1.0 - min(1.0, (pre_range / a) / 8.0)
        score += min(15.0, squeeze * 15.0)
        if squeeze > 0.5:
            reasons.append("range was compressed before the break")
    score += min(15.0, regime_strength * 300.0)
    reasons.append("4h trend %s (EMA%d vs EMA%d)" % (regime, cfg["ema_fast"], cfg["ema_slow"]))
    prev_bar = c1h[i - 1] if i >= 1 else None
    first_break = bool(prev_bar) and (
        (prev_bar["close"] <= hh) if side == "LONG" else (prev_bar["close"] >= ll))
    if first_break:
        score += cfg["fresh_break_bonus"]
        reasons.append("first close beyond the %d-bar range" % dc)
    else:
        score -= cfg["stale_break_penalty"]
        reasons.append("range already broken on an earlier candle")
    ext, ext_cost = extension_score(close, closes, i, a, cfg)
    if ext is not None:
        reasons.append("%.2f ATR from EMA%d" % (ext, int(cfg.get("extension_ema", 9))))
    score -= ext_cost
    if xc is not None:
        since = xc["bars_since_cross"]
        if since <= cfg["ema_cross_fresh_bars"]:
            score += cfg["ema_cross_weight"]
            reasons.append("EMA%d/EMA%d %s cross %d bar(s) ago"
                           % (cfg["ema_cross_fast"], cfg["ema_cross_slow"],
                              "bullish" if xc["trend"] == "bull" else "bearish", since))
        else:
            reasons.append("EMA%d above EMA%d since %d bars"
                           % (cfg["ema_cross_fast"], cfg["ema_cross_slow"], since)
                           if xc["trend"] == "bull"
                           else "EMA%d below EMA%d since %d bars"
                           % (cfg["ema_cross_fast"], cfg["ema_cross_slow"], since))
    score = round(min(100.0, score), 1)
    if score < cfg["score_floor"]:
        return None

    stop_dist = cfg["stop_atr"] * a
    entry = close
    if side == "LONG":
        stop = entry - stop_dist
        target = entry + stop_dist * cfg["reward_risk"]
    else:
        stop = entry + stop_dist
        target = entry - stop_dist * cfg["reward_risk"]

    return {
        "symbol": None,
        "side": side,
        "entry": entry,
        "stop": stop,
        "target": target,
        "stop_dist": stop_dist,
        "atr": a,
        "adx": ax,
        "vol_mult": vol_mult,
        "ema_cross": xc,
        "score": score,
        "reasons": reasons,
        "bar_close_time": bar["close_time"],
        "engine": "breakout",
    }


def cross_signal_at(c1h, c4h, i: int, cfg: dict):
    """Entry taken ON a fresh EMA fast/slow cross, the same event the platform paints.

    Only bars whose cross just printed are considered, and only when the move has
    participation: volume >= ema_cross_entry_volume x the 20-bar average, ADX above
    ema_cross_entry_adx, and the 4h EMA50/EMA200 trend pointing the same way.
    """
    if not cfg.get("ema_cross_entry", True):
        return None
    fast_n, slow_n = int(cfg["ema_cross_fast"]), int(cfg["ema_cross_slow"])
    if i < max(slow_n + 25, cfg["ema_slow"] + 1, 30):
        return None

    bar = c1h[i]
    closes = [c["close"] for c in c1h]
    xc = ema_cross_state(closes, fast_n, slow_n, i)
    if not xc or xc["bars_since_cross"] != 0:
        return None
    if xc["trend"] == "bull":
        side = "LONG"
    else:
        side = "SHORT"

    a = atr(c1h, cfg["atr_len"])[i]
    if a is None or a <= 0:
        return None
    ax = adx_series(c1h, cfg["adx_len"])[i]
    if ax is None or ax < cfg["ema_cross_entry_adx"]:
        return None

    vols = [c["volume"] for c in c1h]
    vol_avg = sum(vols[i - 20:i]) / 20 if i >= 20 else 0.0
    vol_mult = bar["volume"] / vol_avg if vol_avg > 0 else 0.0
    if vol_mult < cfg["ema_cross_entry_volume"]:
        return None

    regime_bars = [c for c in c4h if c["close_time"] <= bar["close_time"]]
    if len(regime_bars) < cfg["ema_slow"] + 1:
        return None
    closes4 = [c["close"] for c in regime_bars]
    ef, es = ema(closes4, cfg["ema_fast"]), ema(closes4, cfg["ema_slow"])
    if ef[-1] is None or es[-1] is None:
        return None
    regime = "up" if ef[-1] > es[-1] else "down"
    if (side == "LONG" and regime != "up") or (side == "SHORT" and regime != "down"):
        return None

    score = 55.0
    reasons = ["fresh EMA%d/EMA%d %s cross on this closed candle"
               % (fast_n, slow_n, "bullish" if side == "LONG" else "bearish")]
    score += min(15.0, (vol_mult - cfg["ema_cross_entry_volume"]) * 15.0 + 5.0)
    reasons.append("volume %.1fx avg" % vol_mult)
    score += min(12.0, max(0.0, (ax - cfg["ema_cross_entry_adx"]) * 0.8))
    reasons.append("ADX %.0f" % ax)
    score += min(10.0, abs(xc["gap_pct"]) * 4.0)
    reasons.append("EMA gap %.2f%%" % xc["gap_pct"])
    if not strong_close(bar, side, cfg):
        return None
    ext, ext_cost = extension_score(bar["close"], closes, i, a, cfg)
    if ext is not None:
        reasons.append("%.2f ATR from EMA%d" % (ext, int(cfg.get("extension_ema", 9))))
    score -= ext_cost
    reasons.append("4h trend %s (EMA%d vs EMA%d)"
                   % (regime, cfg["ema_fast"], cfg["ema_slow"]))
    score = round(min(100.0, score), 1)

    entry = bar["close"]
    stop_dist = cfg["stop_atr"] * a
    if side == "LONG":
        stop = entry - stop_dist
        target = entry + stop_dist * cfg["reward_risk"]
    else:
        stop = entry + stop_dist
        target = entry - stop_dist * cfg["reward_risk"]

    return {
        "symbol": None,
        "side": side,
        "entry": entry,
        "stop": stop,
        "target": target,
        "stop_dist": stop_dist,
        "atr": a,
        "adx": ax,
        "vol_mult": vol_mult,
        "ema_cross": xc,
        "score": score,
        "reasons": reasons,
        "bar_close_time": bar["close_time"],
        "engine": "ema_cross",
    }


def momentum_signal_at(c1h, c4h, i: int, cfg: dict):
    """Volume-spike + momentum entry: the fast, early catch.

    Fires when a closed candle prints at least momentum_volume_multiple times the
    20-bar average volume and the move is real (1-candle or 3-candle change above
    the threshold), while refusing candles that are already stretched. The 4h
    EMA50/200 trend has to point the same way. Stop sits inside the 8-bar swing,
    capped at momentum_max_stop_atr, target at the 1:3 reward.
    """
    if not cfg.get("momentum_entry", True):
        return None
    vlb = cfg["volume_lookback"]
    if i < max(vlb + 3, 12, cfg["ema_slow"] + 1, 30):
        return None

    bar = c1h[i]
    closes = [c["close"] for c in c1h]
    vols = [c["volume"] for c in c1h]
    highs = [c["high"] for c in c1h]
    lows = [c["low"] for c in c1h]

    vol_avg = sum(vols[i - vlb:i]) / vlb
    if vol_avg <= 0:
        return None
    vol_mult = bar["volume"] / vol_avg
    if vol_mult < cfg["momentum_volume_multiple"]:
        return None

    change_1 = (closes[i] - closes[i - 1]) / closes[i - 1] * 100
    change_3 = (closes[i] - closes[i - 3]) / closes[i - 3] * 100
    up = change_1 >= cfg["momentum_change_1"] or change_3 >= cfg["momentum_change_3"]
    down = change_1 <= -cfg["momentum_change_1"] or change_3 <= -cfg["momentum_change_3"]
    if up == down:  # neither, or both (a violent V) - skip
        return None
    if abs(change_1) > cfg["momentum_max_change_1"]:
        return None  # one candle already ran the whole move
    side = "LONG" if up else "SHORT"

    regime_bars = [c for c in c4h if c["close_time"] <= bar["close_time"]]
    if len(regime_bars) < cfg["ema_slow"] + 1:
        return None
    closes4 = [c["close"] for c in regime_bars]
    ef, es = ema(closes4, cfg["ema_fast"]), ema(closes4, cfg["ema_slow"])
    if ef[-1] is None or es[-1] is None:
        return None
    regime = "up" if ef[-1] > es[-1] else "down"
    if (side == "LONG" and regime != "up") or (side == "SHORT" and regime != "down"):
        return None
    regime_strength = abs(ef[-1] - es[-1]) / es[-1]

    a = atr(c1h, cfg["atr_len"])[i]
    ax = adx_series(c1h, cfg["adx_len"])[i]
    if a is None or a <= 0 or ax is None or ax < cfg["momentum_adx_min"]:
        return None
    if not strong_close(bar, side, cfg):
        return None

    price = closes[i]
    swing = 8
    recent_low = min(lows[i - swing:i + 1])
    recent_high = max(highs[i - swing:i + 1])
    if side == "LONG":
        stop_dist = (price - recent_low) * cfg["momentum_stop_fraction"]
    else:
        stop_dist = (recent_high - price) * cfg["momentum_stop_fraction"]
    if stop_dist <= 0:
        return None
    stop_dist = min(stop_dist, cfg["momentum_max_stop_atr"] * a)
    if stop_dist <= 0:
        return None
    if side == "LONG":
        stop = price - stop_dist
        target = price + stop_dist * cfg["reward_risk"]
    else:
        stop = price + stop_dist
        target = price - stop_dist * cfg["reward_risk"]

    score = 52.0
    score += min(20.0, (vol_mult - cfg["momentum_volume_multiple"]) * 10.0 + 6.0)
    score += min(12.0, max(0.0, ax - cfg["momentum_adx_min"]) * 0.6)
    score += min(10.0, abs(change_1) * 1.0)
    score += min(6.0, regime_strength * 200.0)

    reasons = [
        "volume %.1fx the 20-candle average" % vol_mult,
        "move %.1f%% this candle, %.1f%% over 3 candles" % (change_1, change_3),
        "ADX %.0f" % ax,
        "4h trend %s (EMA%d vs EMA%d)" % (regime, cfg["ema_fast"], cfg["ema_slow"]),
        "stop tucked inside the %d-candle swing" % swing,
    ]
    ext, ext_cost = extension_score(price, closes, i, a, cfg)
    if ext is not None:
        reasons.append("%.2f ATR from EMA%d" % (ext, int(cfg.get("extension_ema", 9))))
    score -= ext_cost
    score = round(min(100.0, score), 1)
    return {
        "symbol": None,
        "side": side,
        "entry": price,
        "stop": stop,
        "target": target,
        "stop_dist": stop_dist,
        "atr": a,
        "adx": ax,
        "vol_mult": vol_mult,
        "ema_cross": None,
        "score": score,
        "reasons": reasons,
        "bar_close_time": bar["close_time"],
        "engine": "momentum",
    }


# ---------------------------------------------------------------------------- state


class State:
    """Per-symbol memory so one pair cannot flip-flop between bars."""

    def __init__(self, path: str):
        self.path = Path(path)
        self.data = {}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text())
            except Exception:
                self.data = {}

    def allows(self, symbol: str, side: str, bar_close_time: int, bar_ms: int, cfg: dict) -> bool:
        last = self.data.get(symbol)
        if not last:
            return True
        if last.get("bar_close_time") == bar_close_time:
            return False
        bars_since = max(0, (bar_close_time - last["bar_close_time"]) // bar_ms)
        if last.get("side") == side:
            return bars_since >= cfg["same_side_bars"]
        return bars_since >= cfg["cooldown_bars"]

    def record(self, symbol: str, side: str, bar_close_time: int, score: float) -> None:
        self.data[symbol] = {"side": side, "bar_close_time": bar_close_time, "score": score}

    def heartbeat_due(self, hours: float) -> bool:
        if not hours or hours <= 0:
            return False
        last = float(self.data.get("__meta__", {}).get("last_heartbeat", 0))
        return (time.time() * 1000 - last) > hours * 3600_000

    def mark_heartbeat(self) -> None:
        self.data.setdefault("__meta__", {})["last_heartbeat"] = int(time.time() * 1000)

    def save(self) -> None:
        self.path.write_text(json.dumps(self.data, indent=2, sort_keys=True) + "\n")


# ------------------------------------------------------------------------- telegram


def send_telegram(token: str, chat_id: str, text: str) -> bool:
    url = "https://api.telegram.org/bot%s/sendMessage" % token
    body = json.dumps({"chat_id": chat_id, "text": text,
                       "disable_web_page_preview": True}).encode()
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, data=body,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                if r.status == 200:
                    return True
        except urllib.error.HTTPError as e:
            if e.code == 429:
                try:
                    wait = json.loads(e.read().decode()).get("parameters", {}).get("retry_after", 5)
                except Exception:
                    wait = 5
                time.sleep(min(60, float(wait)))
                continue
            return False
        except Exception:
            time.sleep(2 * (attempt + 1))
    return False


def send_telegram_photo(token: str, chat_id: str, path: str, caption: str = "") -> bool:
    """sendPhoto as multipart/form-data, so no extra library is needed."""
    try:
        image = Path(path).read_bytes()
    except OSError:
        return False
    boundary = "----ott%d" % int(time.time() * 1000)
    body = []
    for name, value in (("chat_id", chat_id), ("caption", caption[:1000])):
        body.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                     % (boundary, name, value)).encode())
    body.append(("--%s\r\nContent-Disposition: form-data; name=\"photo\"; "
                 "filename=\"chart.png\"\r\nContent-Type: image/png\r\n\r\n"
                 % boundary).encode())
    body.append(image)
    body.append(("\r\n--%s--\r\n" % boundary).encode())
    payload = b"".join(body)
    url = "https://api.telegram.org/bot%s/sendPhoto" % token
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=payload, headers={
                "Content-Type": "multipart/form-data; boundary=%s" % boundary})
            with urllib.request.urlopen(req, timeout=30) as r:
                if r.status == 200:
                    return True
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(5 * (attempt + 1))
                continue
            return False
        except Exception:
            time.sleep(2 * (attempt + 1))
    return False


def render_chart(symbol: str, sig: dict, cfg: dict, path: str) -> bool:
    """The candles, EMA9/20 and the entry / stop / target, drawn next to the alert.

    Returns False (and sends nothing) when matplotlib is missing, so a failed
    install can never stop a signal.
    """
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Rectangle
    except Exception:
        return False
    try:
        now = int(time.time() * 1000)
        bars = [b for b in klines(cfg["base_url"], symbol, cfg["signal_interval"], 300)
                if b["close_time"] < now][-int(cfg.get("chart_bars", 120)):]
        if len(bars) < 20:
            return False
        closes = [b["close"] for b in bars]
        e_fast = ema(closes, int(cfg.get("ema_cross_fast", 9)))
        e_slow = ema(closes, int(cfg.get("ema_cross_slow", 20)))
        fig, ax = plt.subplots(figsize=(11, 5.8), dpi=100)
        fig.patch.set_facecolor("#11151c")
        ax.set_facecolor("#11151c")
        for i, b in enumerate(bars):
            colour = "#26a69a" if b["close"] >= b["open"] else "#ef5350"
            ax.plot([i, i], [b["low"], b["high"]], color=colour, lw=0.9, zorder=2)
            lo, hi = min(b["open"], b["close"]), max(b["open"], b["close"])
            ax.add_patch(Rectangle((i - 0.35, lo), 0.7, max(hi - lo, 1e-12),
                                   color=colour, zorder=3))
        ax.plot(range(len(bars)), e_fast, color="#2196f3", lw=1.2,
                label="EMA%d" % int(cfg.get("ema_cross_fast", 9)))
        ax.plot(range(len(bars)), e_slow, color="#ff9800", lw=1.2,
                label="EMA%d" % int(cfg.get("ema_cross_slow", 20)))
        right = len(bars) + 8
        for level, name, colour, style in ((sig["entry"], "entry", "#ffffff", "--"),
                                           (sig["stop"], "stop", "#ef5350", "-"),
                                           (sig["target"], "target", "#26a69a", "-")):
            ax.plot([len(bars) - 15, right], [level, level], color=colour,
                    lw=1.1, ls=style, alpha=0.9)
            ax.text(right, level, " " + name, color=colour, va="center", fontsize=8)
        ax.axhspan(min(sig["entry"], sig["stop"]), max(sig["entry"], sig["stop"]),
                   color="#ffffff", alpha=0.05)
        ax.set_title("%s  %s  (%s)  score %.0f  |  %s"
                     % (symbol, sig["side"], cfg["signal_interval"], sig["score"],
                        str(sig.get("engine", "")).upper()),
                     fontsize=11, loc="left", color="#eeeeee")
        ax.set_xlim(-1, right + 6)
        ax.grid(alpha=0.15)
        ax.tick_params(labelsize=8, colors="#bbbbbb")
        for spine in ax.spines.values():
            spine.set_color("#333333")
        ax.legend(loc="upper left", fontsize=8, framealpha=0.15, labelcolor="#dddddd")
        ticks = [i for i in (0, 20, 40, 60, 80, 100, len(bars) - 1) if i < len(bars)]
        ax.set_xticks(ticks)
        ax.set_xticklabels([datetime.fromtimestamp(bars[i]["open_time"] / 1000, IST)
                            .strftime("%d %b %H:%M") for i in ticks])
        fig.text(0.01, 0.01, "closed %s candles, IST" % cfg["signal_interval"],
                 fontsize=7, color="#777777")
        fig.tight_layout()
        fig.savefig(path, facecolor="#11151c")
        plt.close(fig)
        return True
    except Exception:
        try:
            plt.close("all")
        except Exception:
            pass
        return False


def format_signal(s: dict, cfg: dict, leverage: int | None = None) -> str:
    rr = cfg["reward_risk"]
    leverage = leverage or int(cfg.get("leverage_used", 10))
    risk_pct = 1.0
    sl_pct = abs(s["entry"] - s["stop"]) / s["entry"] * 100
    head = "LONG" if s["side"] == "LONG" else "SHORT"
    partial_r = float(cfg.get("partial_at_r", 2.0))
    xc = s.get("ema_cross")
    if xc:
        since = int(xc["bars_since_cross"])
        when = "this candle" if since == 0 else "%d candle%s ago" % (since, "" if since == 1 else "s")
        cross_line = "ema%d/ema%d  %.8g / %.8g  (%s, %.2f%% apart, crossed %s)" % (
            int(cfg.get("ema_cross_fast", 9)), int(cfg.get("ema_cross_slow", 20)),
            xc["fast"], xc["slow"],
            "bullish" if xc["trend"] == "bull" else "bearish",
            xc["gap_pct"], when)
    else:
        cross_line = None
    if s["side"] == "LONG":
        partial = s["entry"] + s["stop_dist"] * partial_r
    else:
        partial = s["entry"] - s["stop_dist"] * partial_r
    engine = s.get("engine", "breakout")
    if engine == "ema_cross":
        setup = "EMA%d/%d cross" % (int(cfg.get("ema_cross_fast", 9)),
                                    int(cfg.get("ema_cross_slow", 20)))
    elif engine == "momentum":
        setup = "volume spike + momentum"
    else:
        setup = "breakout"
    flow_line = None
    if s.get("flow") is not None:
        flow_line = "flow    taker %.2f  (%s - %s)  [OKX taker vol, display only]" % (
            s["flow"], "buyers in control" if s["flow"] > 1.0 else "sellers in control",
            s.get("flow_verdict", "no data"))
    levels = [
        "setup   %s" % setup,
        "entry   %.8g" % s["entry"],
        "stop    %.8g  (%.2f%% away)" % (s["stop"], sl_pct),
        "take 1  %.8g  (1:%g) - bank half" % (partial, partial_r),
        "target  %.8g  (1:%.0f)" % (s["target"], rr),
        "valid   %.8g - %.8g  (only while price is inside this; past it = skip)"
        % (min(s["entry"], s["stop"]), max(s["entry"], s["stop"])),
    ]
    if cross_line:
        levels += ["", cross_line]
    if flow_line:
        levels += [flow_line]
    z_line = zscore_line(s, cfg)
    if z_line:
        levels += [z_line]
    return "\n".join([
        "%s  %s" % (head, s["symbol"]),
        "quality %.0f/100" % s["score"],
        "",
        *levels,
        "",
        "; ".join(s["reasons"]),
        "",
        "size: risk %.0f%% of account at %dx -> exposure %.2fx account value"
        % (risk_pct, leverage, risk_pct / sl_pct * leverage),
        "leverage note: the stop is %.2f%% against you; at %dx that is %.1f%% of margin."
        % (sl_pct, leverage, sl_pct * leverage),
        "",
        "closed %s candle %s"
        % (cfg["signal_interval"], ist_str(s["bar_close_time"], "%d %b %Y %H:%M")),
    ])


# -------------------------------------------------------------------------- universe


def build_universe(base: str, size: int, min_quote_volume: float = 0.0):
    if FEED["name"] == "okx":
        return okx_universe(FEED["okx"], size, min_quote_volume)
    info = http_json(base + "/api/v3/exchangeInfo")
    tradable = {s["symbol"] for s in info["symbols"]
                if s["quoteAsset"] == "USDT" and s["status"] == "TRADING"}
    tickers = http_json(base + "/api/v3/ticker/24hr")
    rows = []
    for t in tickers:
        sym = t["symbol"]
        if sym not in tradable:
            continue
        base_asset = sym[:-4]
        if base_asset in STABLE_BASES:
            continue
        if any(base_asset.endswith(m) for m in LEVERAGED_MARKERS):
            continue
        try:
            qv = float(t["quoteVolume"])
        except (KeyError, ValueError):
            continue
        try:
            bid, ask = float(t.get("bidPrice") or 0), float(t.get("askPrice") or 0)
            if bid > 0 and ask > 0:
                SPREADS[sym] = (ask - bid) / ((ask + bid) / 2) * 100.0
        except (TypeError, ValueError):
            pass
        if qv > 0 and qv >= min_quote_volume:
            rows.append((sym, qv))
    rows.sort(key=lambda r: r[1], reverse=True)
    return [r[0] for r in rows[:size]]


# ------------------------------------------------------------------------------ run


def _fetch_pair(base: str, sym: str, cfg: dict, now: int):
    c1h = closed(klines(base, sym, cfg["signal_interval"], 500), now)
    c4h = closed(klines(base, sym, cfg["trend_interval"], 400), now)
    return sym, c1h, c4h


def heartbeat_slot(hours: float) -> bool:
    """True on the first scan of each `hours`-long window.

    Deliberately does not depend on state.json: if the state commit fails, an
    every-run heartbeat is worse than no heartbeat at all. Scans land at :03 and
    :33 past the hour, so only the :03 one can qualify, and a late run still does
    up to minute 29.
    """
    if not hours or hours <= 0:
        return False
    now = datetime.now(IST)
    step = max(1, int(round(hours)))
    return now.minute < 30 and now.hour % step == 0


def funnel_text(cfg: dict, stage_counts: Counter) -> str:
    """One line saying where the universe stopped on this candle."""
    labels = [
        ("no_break", "no break of the %d-candle range" % cfg["donchian_bars"]),
        ("volume", "volume under %.1fx avg" % cfg["volume_multiple"]),
        ("adx", "ADX under %.0f" % cfg["adx_min"]),
        ("close", "close too weak"),
        ("score", "score under %d" % cfg["score_floor"]),
        ("bars", "too little history"),
        ("atr", "no ATR/ADX yet"),
        ("cooldown", "already signalled recently"),
    ]
    parts = ["%d %s" % (stage_counts[k], t) for k, t in labels if stage_counts.get(k)]
    return ", ".join(parts) if parts else "nothing in the universe right now"


def heartbeat_text(cfg: dict, scanned: int, with_data: int, found: list,
                   stage_counts: Counter, near: list) -> str:
    """The 'still alive' note, which also says why it was quiet."""
    lines = ["scanner alive - %s" % ist_str(None, "%d %b %H:%M")]
    lines.append("%d pairs scanned, %d had data, %d new signal(s)"
                 % (scanned, with_data, len(found)))
    if found:
        engines = Counter(s.get("engine", "breakout") for s in found)
        lines.append("engines: " + ", ".join("%s %d" % (e, n) for e, n in engines.items()))
        return "\n".join(lines)
    lines.append("held back: " + funnel_text(cfg, stage_counts))
    if near:
        top = sorted(near, reverse=True)[:3]
        lines.append("closest: " + ", ".join("%s %s %.0f/100" % (sym, side, score)
                                             for score, sym, side in top))
    return "\n".join(lines)


def quiet_report(cfg: dict, results) -> tuple:
    """Where the universe stopped on this candle, worked out by relaxing the gates.

    Each pair is re-run with the later gates switched off, so the first gate that
    rejects it is the one reported. Costs a few extra passes, so it only runs when
    a heartbeat is due or when printing a dry run.
    """
    stages = Counter()
    near = []
    all_off = dict(cfg, volume_multiple=0.0, adx_min=0.0, strong_close_min=0.0,
                   score_floor=0.0)
    volume_on = dict(all_off, volume_multiple=cfg["volume_multiple"])
    adx_on = dict(volume_on, adx_min=cfg["adx_min"])
    bare_close = dict(adx_on, strong_close_min=cfg["strong_close_min"])
    for sym, c1h, c4h in results:
        if len(c1h) < cfg["ema_slow"] + 5 or len(c4h) < cfg["ema_slow"] + 5:
            stages["bars"] += 1
            continue
        i = len(c1h) - 1
        if signal_at(c1h, c4h, i, all_off) is None:
            stages["no_break"] += 1
            continue
        if signal_at(c1h, c4h, i, volume_on) is None:
            stages["volume"] += 1
            continue
        if signal_at(c1h, c4h, i, adx_on) is None:
            stages["adx"] += 1
            continue
        got = signal_at(c1h, c4h, i, bare_close)
        if got is None:
            stages["close"] += 1
            continue
        stages["score"] += 1
        near.append((float(got["score"]), sym, got["side"]))
    return stages, near


def record_setup(state, sig: dict) -> None:
    """Keep each printed setup so later runs can say how it ended."""
    setups = state.data.setdefault("__setups__", [])
    for old in setups:
        if old["symbol"] == sig["symbol"] and old["created"] == sig["bar_close_time"]:
            return
    setups.append({
        "symbol": sig["symbol"],
        "side": sig["side"],
        "engine": sig.get("engine", "breakout"),
        "entry": sig["entry"],
        "stop": sig["stop"],
        "target": sig["target"],
        "stop_dist": sig["stop_dist"],
        "score": sig["score"],
        "created": sig["bar_close_time"],
        "status": "waiting",
        "bars": 0,
    })
    state.data["__setups__"] = setups[-60:]


def record_result(state, setup: dict, result: str, r: float) -> None:
    """Append one finished setup to the running record the scoreboard reads."""
    history = state.data.setdefault("__history__", [])
    history.append({
        "symbol": setup["symbol"],
        "side": setup["side"],
        "engine": setup.get("engine", ""),
        "result": result,
        "r": round(r, 2),
        "score": setup.get("score", 0),
        "closed": int(time.time() * 1000),
    })
    state.data["__history__"] = history[-500:]


def next_digest_ms(ts_ms: int) -> int:
    """The 00:03 IST digest that follows ts_ms, in ms."""
    when = datetime.fromtimestamp(ts_ms / 1000, IST) + timedelta(days=1)
    when = when.replace(hour=0, minute=3, second=0, microsecond=0)
    return int(when.timestamp() * 1000)


def guard_check(state, cfg: dict, symbol: str | None = None,
                now: int | None = None) -> dict:
    """Are new alerts paused? A run of stops is the only thing worth reacting to.

    pair mute : mute_pair_stops stops in the same pair inside quiet_hours ->
                that pair hands out no new alerts for mute_pair_hours
    quiet     : quiet_stops stops across the book inside quiet_hours -> no new
                alerts anywhere until the next 00:03 IST digest

    Counts real stops only, not targets, expiries or missed entries: a target is
    the setup working, and the rest never cost anything.
    """
    now = now or int(time.time() * 1000)
    hours = float(cfg.get("quiet_hours", 24) or 24)
    window = hours * 3600_000
    hist = state.data.get("__history__") or []
    stops = [h for h in hist
             if h.get("result") == "stopped" and (h.get("closed") or 0) >= now - window]

    out = {"stops": len(stops), "hours": hours, "quiet_until": None,
           "pair_until": None, "pair_stops": 0, "blocked": False, "reason": None}

    need = int(cfg.get("quiet_stops", 0) or 0)
    if need and len(stops) >= need:
        trigger = sorted(h["closed"] for h in stops)[-need]
        until = next_digest_ms(trigger)
        if now < until:
            out["quiet_until"] = until

    if symbol:
        mine = sorted(h["closed"] for h in stops if h.get("symbol") == symbol)
        out["pair_stops"] = len(mine)
        need_pair = int(cfg.get("mute_pair_stops", 0) or 0)
        if need_pair and len(mine) >= need_pair:
            until = int(mine[-1] + float(cfg.get("mute_pair_hours", 12)) * 3600_000)
            if now < until:
                out["pair_until"] = until

    if out["quiet_until"]:
        out["blocked"], out["reason"] = True, "quiet"
    elif out["pair_until"]:
        out["blocked"], out["reason"] = True, "pair"
    return out


def update_setups(cfg: dict, state, dry_run: bool, verbose: bool = True) -> int:
    """Walk every printed setup forward on the exchange's own candles.

    Sends one short note when something ends:
      entry missed  - price gapped past the stop before it ever filled (the KORU case)
      expired       - never filled while the entry was live
      target / stop - the trade reached its 1:3 target or its stop
      closed        - still open after open_ttl_bars, closed at the last price
    Returns how many notes went out.
    """
    if not cfg.get("follow_ups", True):
        return 0
    setups = state.data.get("__setups__") or []
    if not setups:
        return 0
    ttl = int(cfg.get("entry_ttl_bars", 16))
    open_ttl = int(cfg.get("open_ttl_bars", 48))
    bar_ms = interval_ms(cfg["signal_interval"])
    rr = float(cfg["reward_risk"])
    now = int(time.time() * 1000)
    token, chat = tg_token(), tg_chat()
    sent = 0
    for setup in setups:
        if setup["status"] in ("target", "stopped", "invalid", "expired", "closed"):
            continue
        try:
            bars = [b for b in klines(cfg["base_url"], setup["symbol"], cfg["signal_interval"], 300)
                    if setup["created"] < b["close_time"] < now]
        except Exception:
            continue
        if not bars:
            continue
        note = None
        for bar in bars:
            long_side = setup["side"] == "LONG"
            if setup["status"] == "waiting":
                setup["bars"] = max(0, (bar["close_time"] - setup["created"]) // bar_ms)
                touched_entry = (bar["high"] >= setup["entry"] if long_side
                                 else bar["low"] <= setup["entry"])
                past_stop = (bar["low"] <= setup["stop"] if long_side
                             else bar["high"] >= setup["stop"])
                if past_stop and not touched_entry:
                    setup["status"] = "invalid"
                    record_result(state, setup, "missed", 0.0)
                    note = ("%s %s - entry missed. Price went straight past the stop (%.8g) "
                            "before it filled, so there was nothing to take. Skip it."
                            % (setup["symbol"], setup["side"], setup["stop"]))
                    break
                if touched_entry:
                    setup["status"] = "open"
                    setup["filled_at"] = bar["close_time"]
                    continue
                if setup["bars"] >= ttl:
                    setup["status"] = "expired"
                    record_result(state, setup, "expired", 0.0)
                    note = ("%s %s - never filled after %d candles. Entry is dead, ignore it."
                            % (setup["symbol"], setup["side"], setup["bars"]))
                    break
            elif setup["status"] == "open":
                setup["bars"] = max(0, (bar["close_time"] - setup["filled_at"]) // bar_ms)
                hit_stop = (bar["low"] <= setup["stop"] if long_side
                            else bar["high"] >= setup["stop"])
                hit_target = (bar["high"] >= setup["target"] if long_side
                              else bar["low"] <= setup["target"])
                if hit_stop:
                    setup["status"] = "stopped"
                    record_result(state, setup, "stopped", -1.0)
                    note = ("%s %s - stopped out at %.8g. -1R."
                            % (setup["symbol"], setup["side"], setup["stop"]))
                    break
                if hit_target:
                    setup["status"] = "target"
                    record_result(state, setup, "target", rr)
                    note = ("%s %s - target hit at %.8g. +%gR."
                            % (setup["symbol"], setup["side"], setup["target"], rr))
                    break
                if setup["bars"] >= open_ttl:
                    setup["status"] = "closed"
                    move = (bar["close"] - setup["entry"]) / setup["stop_dist"]
                    r_mult = move if long_side else -move
                    record_result(state, setup, "closed", r_mult)
                    note = ("%s %s - closed after %d candles at %.8g, %+.1fR."
                            % (setup["symbol"], setup["side"], setup["bars"],
                               bar["close"], r_mult))
                    break
        if note:
            sent += 1
            if not dry_run and token and chat:
                send_telegram(token, chat, note)
                time.sleep(0.4)
            if verbose:
                print("  follow-up: " + note)
    return sent


def scoreboard_text(state, cfg: dict) -> str:
    """How the alerts actually did: last 24h and last 7 days, in R."""
    history = state.data.get("__history__") or []
    if not history:
        return ("no closed setups yet - the scoreboard fills in as alerts play out "
                "(target, stop or expired).")
    now = int(time.time() * 1000)
    day = 24 * 3600 * 1000
    open_setups = [x for x in (state.data.get("__setups__") or [])
                   if x["status"] in ("waiting", "open")]
    lines = ["how the alerts did"]
    for label, span in (("last 24h", day), ("last 7 days", 7 * day)):
        rows = [h for h in history if now - h["closed"] <= span]
        if not rows:
            lines.append("%s: nothing closed yet" % label)
            continue
        trades = [h for h in rows if h["result"] in ("target", "stopped", "closed")]
        wins = sum(1 for h in trades if h["r"] > 0)
        total_r = sum(h["r"] for h in trades)
        rate = (100.0 * wins / len(trades)) if trades else 0.0
        lines.append("%s: %d alerts, %d filled, %d target, %d stopped, %d never filled"
                     % (label, len(rows), len(trades),
                        sum(1 for h in rows if h["result"] == "target"),
                        sum(1 for h in rows if h["result"] == "stopped"),
                        sum(1 for h in rows if h["result"] in ("expired", "missed"))))
        lines.append("   win rate %.0f%% on filled setups, %+.1fR total" % (rate, total_r))
    if open_setups:
        lines.append("%d still live (waiting or open)" % len(open_setups))
    return "\n".join(lines)


def scan(cfg: dict, dry_run: bool, size: int | None = None, verbose: bool = True):
    base = cfg["base_url"]
    universe = build_universe(base, size or cfg["universe_size"],
                              cfg.get("min_quote_volume", 0))
    state = State(cfg["state_file"])
    now = int(time.time() * 1000)
    bar_ms = interval_ms(cfg["signal_interval"])
    found = []

    workers = max(1, int(cfg.get("workers", 8)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_fetch_pair, base, sym, cfg, now) for sym in universe]
    results = []
    for fut in futures:
        try:
            results.append(fut.result())
        except Exception as e:
            if verbose:
                print("  ! data error %s" % e)

    with_data = 0
    spread_skips = 0
    muted = 0
    for sym, c1h, c4h in results:
        if not has_history(c1h, c4h, cfg):
            continue
        spread = SPREADS.get(sym)
        if spread is not None and spread > float(cfg.get("max_spread_pct", 0.15)):
            spread_skips += 1
            continue
        with_data += 1
        last = len(c1h) - 1
        if chase_block(c1h, last, cfg):
            continue
        sig = signal_at(c1h, c4h, last, cfg)
        if not sig:
            sig = cross_signal_at(c1h, c4h, last, cfg)
        if not sig:
            sig = momentum_signal_at(c1h, c4h, last, cfg)
        if not sig:
            continue
        if not state.allows(sym, sig["side"], sig["bar_close_time"], bar_ms, cfg):
            continue
        guard = guard_check(state, cfg, sym)
        if guard["blocked"]:
            muted += 1
            if verbose:
                if guard["reason"] == "quiet":
                    print("  muted  %s %s - quiet mode, %d stops in %g hours, back %s"
                          % (sym, sig["side"], guard["stops"], guard["hours"],
                             ist_str(guard["quiet_until"], "%H:%M")))
                else:
                    print("  muted  %s %s - %d stops in this pair, back %s"
                          % (sym, sig["side"], guard["pair_stops"],
                             ist_str(guard["pair_until"], "%H:%M")))
            continue
        sig["symbol"] = sym
        if FEED["name"] == "okx":
            sig["flow"], sig["flow_verdict"] = okx_taker_flow(
                sym[:-4], sig["bar_close_time"], cfg["signal_interval"],
                sig["side"], FEED["okx"])
        else:
            sig["flow"], sig["flow_verdict"] = flow_read(c1h[last], sig["side"])
        closes = [c["close"] for c in c1h]
        sig["z"] = zscore_at(closes, last, int(cfg.get("zscore_len", 75)))
        z_reject = float(cfg.get("zscore_reject", 0) or 0)
        if z_reject > 0 and sig["z"] is not None:
            stretched = ((sig["side"] == "LONG" and sig["z"] > z_reject)
                         or (sig["side"] == "SHORT" and sig["z"] < -z_reject))
            if stretched:
                if verbose:
                    print("  skip   %s %s z %+.2f already extended past %.1f"
                          % (sym, sig["side"], sig["z"], z_reject))
                continue
        found.append(sig)
        state.record(sym, sig["side"], sig["bar_close_time"], sig["score"])
        if verbose:
            print("  SIGNAL %s %s %s score %.0f"
                  % (sym, sig["side"], sig.get("engine", "breakout"), sig["score"]))
        text = format_signal(sig, cfg)
        if not dry_run:
            token = tg_token()
            chat = tg_chat()
            if token and chat:
                delivered = False
                if cfg.get("send_charts", True):
                    chart_path = "chart_%s.png" % sym
                    if render_chart(sym, sig, cfg, chart_path):
                        delivered = send_telegram_photo(token, chat, chart_path, text)
                        try:
                            os.remove(chart_path)
                        except OSError:
                            pass
                if not delivered:
                    send_telegram(token, chat, text)
                time.sleep(0.4)
            record_setup(state, sig)

    update_setups(cfg, state, dry_run, verbose)

    guard = guard_check(state, cfg)
    if guard["quiet_until"] and not dry_run:
        if state.data.get("__quiet_notified__") != guard["quiet_until"]:
            token, chat = tg_token(), tg_chat()
            if token and chat:
                send_telegram(token, chat,
                              "%d stops in the last %g hours - pausing new alerts until the "
                              "next digest (%s). Every setup is getting hit right now, better "
                              "to sit out than to feed it."
                              % (guard["stops"], guard["hours"],
                                 ist_str(guard["quiet_until"], "%H:%M")))
            state.data["__quiet_notified__"] = guard["quiet_until"]
            if verbose:
                print("  quiet mode on: %d stops in %g hours"
                      % (guard["stops"], guard["hours"]))

    quiet = None
    due = heartbeat_slot(cfg.get("heartbeat_hours", 0))
    if due or verbose:
        quiet = quiet_report(cfg, results)

    if due:
        token, chat = tg_token(), tg_chat()
        text = heartbeat_text(cfg, len(universe), with_data, found, quiet[0], quiet[1])
        if guard["quiet_until"]:
            text += ("\nnew alerts paused until %s (%d stops in %g hours)"
                     % (ist_str(guard["quiet_until"], "%H:%M"), guard["stops"], guard["hours"]))
        elif muted:
            text += "\n%d pair(s) resting after stops" % muted
        if not dry_run and token and chat:
            send_telegram(token, chat, text)
        state.mark_heartbeat()
        if verbose:
            print(text)

    if not dry_run:
        state.save()
    if verbose:
        if found:
            conf = sum(1 for x in found if x.get("flow_verdict") == "confirms")
            against = sum(1 for x in found if x.get("flow_verdict") == "against")
            nod = sum(1 for x in found if x.get("flow_verdict") == "no data")
            print("flow trial: %d confirmed, %d against, %d flat/no data"
                  % (conf, against, sum(1 for x in found if x.get("flow_verdict") == "balanced") + nod))
        if quiet:
            print(funnel_text(cfg, quiet[0]))
            if quiet[1]:
                top = sorted(quiet[1], reverse=True)[:5]
                print("closest: " + ", ".join("%s %s %.0f" % (sym, side, score)
                                              for score, sym, side in top))
        if spread_skips:
            print("skipped %d pair(s) on a wide bid-ask spread" % spread_skips)
        tail = ", %d muted" % muted if muted else ""
        print("scanned %d pairs, %d new signal(s)%s" % (len(universe), len(found), tail))
    return found


def ema_cross_scan(cfg: dict, size: int | None = None, bars: int = 2,
                   dry_run: bool = False, verbose: bool = True):
    """Pure EMA fast/slow cross screen - the same event your platform paints on the chart.

    Lists every pair in the universe whose EMA(fast) crossed EMA(slow) on Close within the
    last `bars` closed candles. Informational only: it does not touch state.json and it is
    not a trade signal on its own.
    """
    base = cfg["base_url"]
    universe = build_universe(base, size or cfg["universe_size"],
                              cfg.get("min_quote_volume", 0))
    now = int(time.time() * 1000)
    fast_n, slow_n = int(cfg["ema_cross_fast"]), int(cfg["ema_cross_slow"])
    workers = max(1, int(cfg.get("workers", 8)))

    def one(sym):
        c1h = closed(klines(base, sym, cfg["signal_interval"], 300), now)
        if len(c1h) < slow_n + 5:
            return None
        closes = [c["close"] for c in c1h]
        xc = ema_cross_state(closes, fast_n, slow_n, len(closes) - 1)
        if not xc or xc["bars_since_cross"] > bars:
            return None
        return {"symbol": sym, "close": closes[-1], "cross": xc,
                "close_time": c1h[-1]["close_time"]}

    rows = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one, sym) for sym in universe]
    for fut in futures:
        try:
            r = fut.result()
        except Exception as e:
            if verbose:
                print("  ! data error %s" % e)
            continue
        if r:
            rows.append(r)

    rows.sort(key=lambda r: -abs(r["cross"]["gap_pct"]))
    bulls = [r for r in rows if r["cross"]["trend"] == "bull"]
    bears = [r for r in rows if r["cross"]["trend"] == "bear"]
    out = ["EMA%d/EMA%d crosses, %s chart, last %d closed candle(s)"
           % (fast_n, slow_n, cfg["signal_interval"], bars), ""]
    for title, group in (("BULLISH", bulls), ("BEARISH", bears)):
        out.append(title)
        if not group:
            out.append("  (none)")
        for r in group:
            xc = r["cross"]
            since = xc["bars_since_cross"]
            out.append("  %-12s close %.8g   ema%d %.8g / ema%d %.8g   %+.2f%%   cross %s"
                       % (r["symbol"], r["close"], fast_n, xc["fast"], slow_n, xc["slow"],
                          xc["gap_pct"],
                          "this candle" if since == 0 else ("%d candle%s ago"
                                                            % (since, "" if since == 1 else "s"))))
        out.append("")
    out.append("scanned %d pairs, %d cross(es)" % (len(universe), len(rows)))
    text = "\n".join(out)

    if not dry_run:
        token = tg_token()
        chat = tg_chat()
        if token and chat and rows:
            send_telegram(token, chat, text)
    if verbose:
        print(text)
    return text, rows


def okx_movers(min_volume: float = 20_000_000, top: int = 10) -> str:
    """24h movers among liquid USDT perpetuals - context for the day, not a signal."""
    info = http_json(FEED["okx"] + "/api/v5/public/instruments?instType=SWAP")
    crypto = {i["instId"] for i in info.get("data", [])
              if i.get("instCategory", "1") == "1"}
    tick = http_json(FEED["okx"] + "/api/v5/market/tickers?instType=SWAP")
    rows = []
    for t in tick.get("data", []):
        inst = t.get("instId", "")
        if not inst.endswith("-USDT-SWAP") or inst not in crypto:
            continue
        asset = inst.split("-")[0]
        if asset in STABLE_BASES or asset in OKX_STOCK_PERPS:
            continue
        if any(asset.endswith(m) for m in LEVERAGED_MARKERS):
            continue
        try:
            last = float(t.get("last") or 0)
            opn = float(t.get("open24h") or 0)
            qv = float(t.get("volCcy24h") or 0) * last
        except (TypeError, ValueError):
            continue
        if not last or not opn:
            continue
        if qv >= min_volume:
            rows.append((asset + "USDT", (last - opn) / opn * 100.0, qv))
    ups = sorted(rows, key=lambda r: -r[1])[:top]
    downs = sorted(rows, key=lambda r: r[1])[:top]
    out = ["24h movers (USDT perps, volume over $%dM) - %s"
           % (int(min_volume / 1e6), ist_str(None, "%d %b %Y %H:%M")), "", "UP"]
    out += ["  %-12s %+6.1f%%   $%4.0fM" % (s, c, q / 1e6) for s, c, q in ups]
    out += ["", "DOWN"]
    out += ["  %-12s %+6.1f%%   $%4.0fM" % (s, c, q / 1e6) for s, c, q in downs]
    return "\n".join(out)


def movers_digest(base: str, min_volume: float = 20_000_000, top: int = 10) -> str:
    """24h movers among liquid USDT pairs - context for the day, not a signal."""
    if FEED["name"] == "okx":
        return okx_movers(min_volume, top)
    tickers = http_json(base + "/api/v3/ticker/24hr")
    rows = []
    for t in tickers:
        sym = t["symbol"]
        if not sym.endswith("USDT"):
            continue
        asset = sym[:-4]
        if asset in STABLE_BASES or asset.endswith("USD"):
            continue
        if any(asset.endswith(m) for m in LEVERAGED_MARKERS):
            continue
        try:
            qv = float(t.get("quoteVolume", 0))
            chg = float(t.get("priceChangePercent", 0))
        except (TypeError, ValueError):
            continue
        if qv >= min_volume:
            rows.append((sym, chg, qv))
    ups = sorted(rows, key=lambda r: -r[1])[:top]
    downs = sorted(rows, key=lambda r: r[1])[:top]
    out = ["24h movers (USDT, volume over $%dM) - %s"
           % (int(min_volume / 1e6), ist_str(None, "%d %b %Y %H:%M")), "", "UP"]
    out += ["  %-12s %+6.1f%%   $%4.0fM" % (s, c, q / 1e6) for s, c, q in ups]
    out += ["", "DOWN"]
    out += ["  %-12s %+6.1f%%   $%4.0fM" % (s, c, q / 1e6) for s, c, q in downs]
    return "\n".join(out)


def load_config(path: str | None = None) -> dict:
    """Defaults are built in, so no config.json file is required.

    If a config.json exists next to this script it is merged over the defaults;
    environment variables (BINANCE_BASE) still win.
    """
    cfg = dict(DEFAULT_CONFIG)
    p = Path(path or "config.json")
    if p.exists():
        cfg.update(json.loads(p.read_text()))
    if os.environ.get("BINANCE_BASE"):
        cfg["base_url"] = os.environ["BINANCE_BASE"]
    if os.environ.get("SCANNER_FEED"):
        cfg["feed"] = os.environ["SCANNER_FEED"]
    set_feed(cfg)
    return cfg


def main() -> None:
    ap = argparse.ArgumentParser(description="Ott-scanner: major-move scanner for top USDT pairs")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--dry-run", action="store_true", help="print signals, send nothing, keep no state")
    ap.add_argument("--size", type=int, default=None, help="override universe size")
    ap.add_argument("--test-telegram", action="store_true", help="send a hello message and exit")
    ap.add_argument("--digest", action="store_true", help="send the 24h movers digest and exit")
    ap.add_argument("--ema-cross", action="store_true",
                    help="list pairs whose EMA9/EMA20 crossed on Close recently, then exit")
    ap.add_argument("--cross-bars", type=int, default=2,
                    help="how many closed candles back the EMA cross may be (default 2)")
    args = ap.parse_args()
    cfg = load_config(args.config)

    if args.digest:
        text = movers_digest(cfg["base_url"])
        text = text + "\n\n" + scoreboard_text(State(cfg["state_file"]), cfg)
        token = tg_token()
        chat = tg_chat()
        if token and chat and not args.dry_run:
            send_telegram(token, chat, text)
        print(text)
        return

    if args.ema_cross:
        ema_cross_scan(cfg, size=args.size, bars=args.cross_bars, dry_run=args.dry_run)
        return

    if args.test_telegram:
        token = tg_token()
        chat = tg_chat()
        if not token or not chat:
            raise SystemExit("TG_TOKEN / TG_CHAT_ID are not set (or TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)")
        ok = send_telegram(token, chat, "Ott-scanner is wired up. Signals will arrive here.")
        print("telegram ok" if ok else "telegram FAILED")
        return

    scan(cfg, dry_run=args.dry_run, size=args.size)


if __name__ == "__main__":
    main()
