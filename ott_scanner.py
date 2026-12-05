#!/usr/bin/env python3
"""
Clean High-Probability Crypto Scanner (Slightly Relaxed + Heartbeat)

Filters:
1. OTT crossover on 1H closed candle
2. Price above/below 50-EMA (slightly relaxed)
3. Volume > 1.2x of last 20 candles average
4. Minimum 24h volume $3 Million
5. 6-hour anti-flip protection
6. Stop Loss = 1.5 × ATR | Take Profit = 1:2 RR
7. Heartbeat message every run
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
MIN_QUOTE_VOLUME = float(os.getenv("MIN_QUOTE_VOLUME", "3000000"))  # $3M+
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
            req = urllib.request.Request(url, headers={"User-Agent": "ott-scanner/1.1"})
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


def atr(highs, lows, closes, period=14):
    trs = []
    for i in range(1, len(closes)):
        tr = max(highs[i] - lows[i],
                 abs(highs[i] - closes[i - 1]),
                 abs(lows[i] - closes[i - 1]))
        trs.append(tr)
    if len(trs) < period:
        return 0.0
    return sum(trs[-period:]) / period


def last_signal(closes, highs, lows, volumes):
    if len(closes) < 80:
        return None

    mavg, ott = compute_ott(closes)
    i = len(closes) - 1

    buy_cross = mavg[i] > ott[i] and mavg[i - 1] <= ott[i - 1]
    sell_cross = mavg[i] < ott[i] and mavg[i - 1] >= ott[i - 1]

    if not (buy_cross or sell_cross):
        return None

    # Volume filter (relaxed to 1.2x)
    vol_avg = sum(volumes[i - 20:i]) / 20
    if volumes[i] < 1.2 * vol_avg:
        return None

    current_atr = atr(highs, lows, closes, 14)
    price = closes[i]
    if current_atr <= 0:
        return None

    # Trend filter (slightly relaxed)
    ema50 = ema(closes, 50)
    if ema50[i] is None:
        return None

    if buy_cross and price > ema50[i]:
        sl = price - (1.5 * current_atr)
        tp = price + (2 * (price - sl))
        return {
            "side": "BUY",
            "price": price,
            "sl": sl,
            "tp": tp
        }

    if sell_cross and price < ema50[i]:
        sl = price + (1.5 * current_atr)
        tp = price - (2 * (sl - price))
        return {
            "side": "SELL",
            "price": price,
            "sl": sl,
            "tp": tp
        }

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
        kl = http_get("/api/v3/klines", {
            "symbol": sym,
            "interval": INTERVAL,
            "limit": CANDLES
        })
        now_ms = int(time.time() * 1000)
        kl = [k for k in kl if k[6] < now_ms]

        if len(kl) < 80:
            return None

        closes = [float(k[4]) for k in kl]
        highs = [float(k[2]) for k in kl]
        lows = [float(k[3]) for k in kl]
        volumes = [float(k[5]) for k in kl]

        sig = last_signal(closes, highs, lows, volumes)
        if sig:
            sig["sym"] = sym
            sig["close_ms"] = kl[-1][6]
            return sig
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


def fmt(p):
    if p >= 100:
        return f"{p:,.2f}"
    if p >= 1:
        return f"{p:.4f}".rstrip("0").rstrip(".")
    return f"{p:.6f}".rstrip("0").rstrip(".")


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

        if prev.get("side") and prev["side"] != side:
            if now_ms - prev.get("ts", 0) < cooldown_ms:
                continue
        if prev.get("side") == side and now_ms - prev.get("ts", 0) < cooldown_ms:
            continue

        fresh.append(r)

    print(f"Signals found: {len(results)} | After filters: {len(fresh)}")

    # Heartbeat - so you know the bot is alive
    heartbeat = f"OTT Scanner alive | {datetime.now(timezone.utc):%d %b %H:%M} UTC | New signals: {len(fresh)}"
    send_telegram(heartbeat)

    if not fresh:
        save_state(state)
        return

    lines = [f"HIGH PROBABILITY CRYPTO SIGNALS\n{datetime.now(timezone.utc):%d %b %H:%M} UTC\n"]

    for r in sorted(fresh, key=lambda x: x["close_ms"], reverse=True):
        icon = "GREEN" if r["side"] == "BUY" else "RED"
        link = f"https://www.tradingview.com/chart/?symbol=BINANCE:{r['sym']}&interval=60"

        msg = (
            f"{icon} {r['side']}  {r['sym'][:-4]}/USDT\n"
            f"Entry: {fmt(r['price'])}\n"
            f"Stop Loss: {fmt(r['sl'])}\n"
            f"Take Profit: {fmt(r['tp'])}\n"
            f"Risk:Reward = 1:2\n"
            f"{link}"
        )
        lines.append(msg)
        last[r["sym"]] = {"side": r["side"], "ts": now_ms}

    full_msg = "\n\n".join(lines)
    send_telegram(full_msg)
    save_state(state)


if __name__ == "__main__":
    main()
