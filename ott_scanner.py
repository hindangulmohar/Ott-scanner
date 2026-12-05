#!/usr/bin/env python3
"""
Volume Spike + Momentum Scanner
Designed to catch early strong moves.

Logic:
- 30-minute timeframe
- Strong volume spike (2.8x average)
- Clear upward price momentum
- Minimum liquidity filter
- Anti-spam protection
- Time in IST
- Heartbeat every 2 hours
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta

BASE = os.getenv("BINANCE_BASE", "https://data-api.binance.vision")
INTERVAL = "30m"
TOP_N = int(os.getenv("TOP_N", "180"))
MIN_QUOTE_VOLUME = float(os.getenv("MIN_QUOTE_VOLUME", "2500000"))  # $2.5M+
CANDLES = 100
COOLDOWN_HOURS = 4
STATE_FILE = "state.json"
TG_TOKEN = os.getenv("TG_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "")

IST = timezone(timedelta(hours=5, minutes=30))

STABLES = {"USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD", "USDE", "EUR", "AEUR", "UST", "PAXG", "XUSD", "USD1"}


def http_get(path, params=None, retries=3):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "volume-scanner/1.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            last = e
            time.sleep(1.4 * (attempt + 1))
    raise last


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


def check_momentum(klines):
    """
    Returns signal dict if strong volume + momentum is detected on the last closed candle.
    """
    if len(klines) < 30:
        return None

    # Only closed candles
    now_ms = int(time.time() * 1000)
    kl = [k for k in klines if k[6] < now_ms]
    if len(kl) < 30:
        return None

    closes = [float(k[4]) for k in kl]
    volumes = [float(k[5]) for k in kl]
    highs = [float(k[2]) for k in kl]
    lows = [float(k[3]) for k in kl]

    i = len(closes) - 1

    # Volume spike
    vol_avg = sum(volumes[i-20:i]) / 20
    if vol_avg <= 0:
        return None

    current_vol = volumes[i]
    vol_ratio = current_vol / vol_avg

    if vol_ratio < 2.8:          # Strong volume required
        return None

    # Price momentum (last 1-3 candles)
    change_1 = (closes[i] - closes[i-1]) / closes[i-1] * 100
    change_3 = (closes[i] - closes[i-3]) / closes[i-3] * 100

    # Must show clear upward momentum
    if change_1 < 1.8 and change_3 < 3.5:
        return None

    # Avoid buying extreme extensions in one candle
    if change_1 > 12:
        return None

    price = closes[i]
    recent_high = max(highs[i-8:i+1])
    recent_low = min(lows[i-8:i+1])

    # Simple stop and target
    sl = price - (price - recent_low) * 0.7
    risk = price - sl
    if risk <= 0:
        return None
    tp = price + risk * 2.2          # roughly 1:2.2

    return {
        "side": "BUY",
        "price": price,
        "sl": sl,
        "tp": tp,
        "vol_ratio": vol_ratio,
        "change_1": change_1,
        "change_3": change_3,
        "close_ms": kl[i][6]
    }


def scan_symbol(sym):
    try:
        kl = http_get("/api/v3/klines", {
            "symbol": sym,
            "interval": INTERVAL,
            "limit": CANDLES
        })
        sig = check_momentum(kl)
        if sig:
            sig["sym"] = sym
            return sig
    except Exception as e:
        print(f"[warn] {sym}: {e}", file=sys.stderr)
    return None


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"last": {}, "last_heartbeat": 0}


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
    print(f"Scanning {len(symbols)} pairs on 30m (Volume Momentum)...")

    with ThreadPoolExecutor(max_workers=10) as ex:
        results = [r for r in ex.map(scan_symbol, symbols) if r]

    fresh = []
    for r in results:
        sym = r["sym"]
        prev = last.get(sym, {})
        if now_ms - prev.get("ts", 0) < cooldown_ms:
            continue
        fresh.append(r)

    print(f"Raw signals: {len(results)} | After cooldown: {len(fresh)}")

    now_ist = datetime.now(IST).strftime("%d %b %I:%M %p IST")

    # Heartbeat every 2 hours
    last_hb = state.get("last_heartbeat", 0)
    if now_ms - last_hb > 2 * 3600 * 1000:
        send_telegram(f"Volume Scanner alive | {now_ist} | New signals: {len(fresh)}")
        state["last_heartbeat"] = now_ms

    if not fresh:
        save_state(state)
        return

    lines = [f"VOLUME MOMENTUM SIGNALS\n{now_ist}\n"]

    for r in sorted(fresh, key=lambda x: x["vol_ratio"], reverse=True):
        link = f"https://www.tradingview.com/chart/?symbol=BINANCE:{r['sym']}&interval=30"
        msg = (
            f"GREEN BUY  {r['sym'][:-4]}/USDT\n"
            f"Entry: {fmt(r['price'])}\n"
            f"Stop Loss: {fmt(r['sl'])}\n"
            f"Take Profit: {fmt(r['tp'])}\n"
            f"Volume: {r['vol_ratio']:.1f}x | 1h change: {r['change_1']:.1f}%\n"
            f"{link}"
        )
        lines.append(msg)
        last[r["sym"]] = {"ts": now_ms}

    full_msg = "\n\n".join(lines)
    send_telegram(full_msg)
    save_state(state)


if __name__ == "__main__":
    main()
