#!/usr/bin/env python3
"""
Ott-scanner: major-move scanner for the top N USDT pairs on Binance.

Runs on 30-minute closed candles with a 4h trend filter, three entry engines:
  breakout   - 20-bar range break with volume and ADX confirmation
  ema_cross  - fresh EMA9/EMA20 cross on Close with volume and trend agreement
  momentum   - volume spike + price momentum, the faster earlier catch
Never acts on a forming candle, never emits buy-then-sell for the same pair a bar
apart, and pushes each signal to Telegram with entry / stop / 1:3 target.
Every time in the message is India Standard Time.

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
STABLE_BASES = {
    "USDT", "USDC", "BUSD", "FDUSD", "TUSD", "DAI", "USDP", "EUR", "GBP", "AEUR",
    "USD", "RLUSD", "RWUSD", "USTC", "GHO", "USDY", "U", "TRY", "BRL",
    "PAXG", "XAUT", "USD1", "USDE", "BFUSD",
}
LEVERAGED_MARKERS = ("UP", "DOWN", "BULL", "BEAR", "3L", "3S", "5L", "5S")

DEFAULT_CONFIG = {
    "base_url": DEFAULT_BASE,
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
    "ema_cross_entry": True,
    "ema_cross_entry_volume": 1.5,
    "ema_cross_entry_adx": 20.0,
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


def klines(base: str, symbol: str, interval: str, limit: int = 500, start_ms: int | None = None):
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
            "close_time": int(k[6]),
        }
        for k in raw
    ]


def closed(candles, now_ms: int | None = None):
    """Drop the still-forming candle."""
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    return [c for c in candles if c["close_time"] < now_ms]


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
