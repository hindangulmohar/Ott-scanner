#!/usr/bin/env python3
"""
Volume Spike + Momentum Scanner
- Supports full scan
- Supports scanning a specific coin (via SCAN_COIN)
- Nice Telegram buttons
- IST time + Heartbeat every 2 hours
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
MIN_QUOTE_VOLUME = float(os.getenv("MIN_QUOTE_VOLUME", "2500000"))
CANDLES = 100
COOLDOWN_HOURS = 4
STATE_FILE = "state.json"
TG_TOKEN = os.getenv("TG_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "")
SCAN_COIN = os.getenv("SCAN_COIN", "").strip().upper()  # e.g. BTC or BTCUSDT

IST = timezone(timedelta(hours=5, minutes=30))

STABLES = {"USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD", "USDE", "EUR", "AEUR", "UST", "PAXG", "XUSD", "USD1"}


def http_get(path, params=None, retries=3):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "volume-scanner/1.2"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            last = e
            time.sleep(1.4 * (attempt + 1))
    raise last


def get_symbols():
    if SCAN_COIN:
        # Single coin mode
        coin = SCAN_COIN
        if not coin.endswith("USDT"):
            coin += "USDT"
        return [coin]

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
    if len(klines) < 30:
        return None

    now_ms = int(time.time() * 1000)
    kl = [k for k in klines if k[6] < now_ms]
    if len(kl) < 30:
        return None

    closes = [float(k[4]) for k in kl]
    volumes = [float(k[5]) for k in kl]
    highs = [float(k[2]) for k in kl]
    lows = [float(k[3]) for k in kl]

    i = len(closes) - 1

    vol_avg = sum(volumes[i-20:i]) / 20
    if vol_avg <= 0:
        return None

    current_vol = volumes[i]
    vol_ratio = current_vol / vol_avg

    if vol_ratio < 2.8:
        return None

    change_1 = (closes[i] - closes[i-1]) / closes[i-1] * 100
    change_3 = (closes[i] - closes[i-3]) / closes[i-3] * 100

    if change_1 < 1.8 and change_3 < 3.5:
        return None

    if change_1 > 12:
        return None

    price = closes[i]
    recent_low = min(lows[i-8:i+1])

    sl = price - (price - recent_low) * 0.7
    risk = price - sl
    if risk <= 0:
        return None
    tp = price + risk * 2.2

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


def send_telegram(text, buttons=None):
    if not (TG_TOKEN and TG_CHAT_ID):
        print("[dry-run]\n" + text)
        return True

    payload = {
        "chat_id": TG_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }

    if buttons:
        payload["reply_markup"] = json.dumps({"inline_keyboard": buttons})

    data = urllib.parse.urlencode(payload).encode()
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"

    try:
        urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=20).read()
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
    mode = f"Single coin: {SCAN_COIN}" if SCAN_COIN else f"Full scan ({len(symbols)} pairs)"
    print(f"Mode: {mode}")

    with ThreadPoolExecutor(max_workers=10) as ex:
        results = [r for r in ex.map(scan_symbol, symbols) if r]

    fresh = []
    for r in results:
        sym = r["sym"]
        prev = last.get(sym, {})
        if now_ms - prev.get("ts", 0) < cooldown_ms and not SCAN_COIN:
            continue
        fresh.append(r)

    now_ist = datetime.now(IST).strftime("%d %b %I:%M %p IST")

    # Heartbeat every 2 hours (only on full scan)
    if not SCAN_COIN:
        last_hb = state.get("last_heartbeat", 0)
        if now_ms - last_hb > 2 * 3600 * 1000:
            send_telegram(f"Volume Scanner alive | {now_ist} | New signals: {len(fresh)}")
            state["last_heartbeat"] = now_ms

    if not fresh:
        if SCAN_COIN:
            send_telegram(f"No strong volume momentum found for <b>{SCAN_COIN}</b>\n{now_ist}")
        save_state(state)
        return

    for r in sorted(fresh, key=lambda x: x["vol_ratio"], reverse=True):
        sym = r["sym"]
        chart_link = f"https://www.tradingview.com/chart/?symbol=BINANCE:{sym}&interval=30"
        binance_link = f"https://www.binance.com/en/trade/{sym}"

        text = (
            f"<b>GREEN BUY</b>  {sym[:-4]}/USDT\n\n"
            f"Entry: <b>{fmt(r['price'])}</b>\n"
            f"Stop Loss: {fmt(r['sl'])}\n"
            f"Take Profit: {fmt(r['tp'])}\n\n"
            f"Volume: {r['vol_ratio']:.1f}x\n"
            f"Change: {r['change_1']:.1f}%\n"
            f"Time: {now_ist}"
        )

        buttons = [[
            {"text": "View Chart", "url": chart_link},
            {"text": "Binance", "url": binance_link}
        ]]

        send_telegram(text, buttons)
        last[sym] = {"ts": now_ms}
        time.sleep(0.3)

    save_state(state)


if __name__ == "__main__":
    main()
