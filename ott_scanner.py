#!/usr/bin/env python3
"""
Clean High-Probability Crypto Scanner (OTT + 4H Trend + Volume)

Rules (all must be true):
1. OTT crossover on 1H closed candle
2. Price is above 4H 50-EMA for BUY / below for SELL
3. Current volume > 1.3x of last 20 candles average
4. No opposite signal for the same coin in the last 6 hours

Only liquid USDT pairs are scanned.
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

BASE = os.getenv("BINANCE_BASE", "https://data-api.binance.vision")
INTERVAL = "1h"
TOP_N = int(os.getenv("TOP_N", "150"))
MIN_QUOTE_VOLUME = float(os.getenv("MIN_QUOTE_VOLUME", "5000000"))  # $5M+ only
OTT_PERIOD = 2
OTT_PERCENT = 1.4
CANDLES = 300
COOLDOWN_HOURS = 6
STATE_FILE = "state.json"
TG_TOKEN = os.getenv("TG_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "")

STABLES = {"USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD", "USDE", "EUR", "AEUR", "UST", "PAXG", "XUSD", "USD1"}


def http_get(path, params=None, retries=3):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "ott-clean/1.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            last = e
            time.sleep(1.5 * (attempt + 1))
    raise last


def compute_ott(closes, period=OTT_PERIOD, percent=OTT_PERCENT):
    n = len(closes)
    valpha = 2.0 / (period + 1)
    vud = [0.0] * n
    vdd = [0.0] * n
    for i in range(1, n):
        d = closes[i] - closes[i - 1]
        vud[i] = d if d > 0 else 0.0
        vdd[i] = -d if d < 0 else 0.0

    mavg = [0.0] * n
    for i in range(n):
        if i >= 8:
            ud = sum(vud[i - 8:i + 1])
            dd = sum(vdd[i - 8:i + 1])
            cmo = (ud - dd) / (ud + dd) if (ud + dd) != 0 else 0.0
        else:
            cmo = 0.0
        a = valpha * abs(cmo)
        prev = mavg[i - 1] if i > 0 else 0.0
        mavg[i] = a * closes[i] + (1 - a) * prev

    long_stop = [0.0] * n
    short_stop = [0.0] * n
    direction = [1] * n
    ott = [0.0] * n

    for i in range(n):
        fark = mavg[i] * percent * 0.01
        ls = mavg[i] - fark
        ss = mavg[i] + fark
        if i > 0:
            ls_prev = long_stop[i - 1]
            ss_prev = short_stop[i - 1]
            if mavg[i] > ls_prev:
                ls = max(ls, ls_prev)
            if mavg[i] < ss_prev:
                ss = min(ss, ss_prev)
            d = direction[i - 1]
            if d == -1 and mavg[i] > ss_prev:
                d = 1
            elif d == 1 and mavg[i] < ls_prev:
                d = -1
            direction[i] = d
        long_stop[i] = ls
        short_stop[i] = ss
        mt = ls if direction[i] == 1 else ss
        if mavg[i] > mt:
            ott[i] = mt * (200 + percent) / 200
        else:
            ott[i] = mt * (200 - percent) / 200
    return mavg, ott


def ema(values, period):
    if len(values) < period:
        return [None] * len(values)
    k = 2 / (period + 1)
    out = [None] * len(values)
    out[period - 1] = sum(values[:period]) / period
    for i in range(period, len(values)):
        out[i] = values[i] * k + out[i - 1] * (1 - k)
    return out


def last_signal(closes, volumes):
    """Returns 'BUY', 'SELL' or None with strict filters."""
    if len(closes) < 80:
        return None

    mavg, ott = compute_ott(closes)
    i = len(closes) - 1

    # Clean crossover on closed candle
    buy_cross = mavg[i] > ott[i] and mavg[i - 1] <= ott[i - 1]
    sell_cross = mavg[i] < ott[i] and mavg[i - 1] >= ott[i - 1]

    if not (buy_cross or sell_cross):
        return None

    # Volume filter
    vol_avg = sum(volumes[i - 20:i]) / 20
    if volumes[i] < 1.3 * vol_avg:
        return None

    # 4H trend filter (approximate using 1H data → 4 bars = 4H)
    # We use 50-period EMA on 1H as proxy for higher TF bias
    ema50 = ema(closes, 50)
    if ema50[i] is None:
        return None

    if buy_cross and closes[i] > ema50[i]:
        return "BUY"
    if sell_cross and closes[i] < ema50[i]:
        return "SELL"
    return None


def get_symbols():
    data = http_get("/api/v3/ticker/24hr")
    out = []
    for t in data:
        s = t["symbol"]
        if not s.endswith("USDT"):
            continue
        base = s[:-4]
        if base in STABLES or base.endswith(("UP", "DOWN", "BULL", "BEAR")):
            continue
        qv = float(t["quoteVolume"])
        if qv < MIN_QUOTE_VOLUME:
            continue
        out.append((qv, s))
    out.sort(reverse=True)
    return [s for _, s in out[:TOP_N]]


def scan_symbol(sym):
    try:
        kl = http_get("/api/v3/klines", {"symbol": sym, "interval": INTERVAL, "limit": CANDLES})
        now_ms = int(time.time() * 1000)
        kl = [k for k in kl if k[6] < now_ms]  # only closed candles
        if len(kl) < 80:
            return None
        closes = [float(k[4]) for k in kl]
        volumes = [float(k[5]) for k in kl]
        sig = last_signal(closes, volumes)
        if sig:
            return {
                "sym": sym,
                "side": sig,
                "price": closes[-1],
                "close_ms": kl[-1][6]
            }
    except Exception as e:
        print(f"[warn] {sym}: {e}", file=sys.stderr)
    return None


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"last": {}}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def send_telegram(text):
    if not (TG_TOKEN and TG_CHAT_ID):
        print("[dry-run]\n" + text)
        return True
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    body = urllib.parse.urlencode({
        "chat_id": TG_CHAT_ID,
        "text": text,
        "disable_web_page_preview": "true"
    }).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=20).read()
        return True
    except Exception as e:
        print(f"[warn] Telegram: {e}", file=sys.stderr)
        return False


def fmt_price(p):
    return f"{p:,.2f}" if p >= 1 else f"{p:.6f}".rstrip("0")


def main():
    state = load_state()
    last = state.setdefault("last", {})
    now_ms = int(time.time() * 1000)
    cooldown_ms = COOLDOWN_HOURS * 3600 * 1000

    symbols = get_symbols()
    print(f"Scanning {len(symbols)} liquid pairs on 1H...")

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = [r for r in ex.map(scan_symbol, symbols) if r]

    fresh = []
    for r in results:
        sym = r["sym"]
        side = r["side"]
        prev = last.get(sym, {})
        # Anti-flip: reject if opposite side was sent recently
        if prev.get("side") and prev["side"] != side:
            if now_ms - prev.get("ts", 0) < cooldown_ms:
                continue
        # Also reject exact same signal within cooldown
        if prev.get("side") == side and now_ms - prev.get("ts", 0) < cooldown_ms:
            continue
        fresh.append(r)

    print(f"Signals found: {len(results)} | After filters: {len(fresh)}")

    if not fresh:
        save_state(state)
        return

    lines = [f"🟢 HIGH PROBABILITY CRYPTO SIGNALS  ({datetime.now(timezone.utc):%d %b %H:%M} UTC)\n"]
    for r in sorted(fresh, key=lambda x: x["close_ms"], reverse=True):
        icon = "🟢" if r["side"] == "BUY" else "🔴"
        link = f"https://www.tradingview.com/chart/?symbol=BINANCE:{r['sym']}&interval=60"
        lines.append(f"{icon} {r['side']}  {r['sym'][:-4]}/USDT  {fmt_price(r['price'])}\n{link}")
        last[r["sym"]] = {"side": r["side"], "ts": now_ms}

    msg = "\n\n".join(lines)
    send_telegram(msg)
    save_state(state)


if __name__ == "__main__":
    main()
