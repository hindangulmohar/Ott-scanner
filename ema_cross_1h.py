#!/usr/bin/env python3
"""1H EMA 9/20 cross alert: the cross your exchange paints, on the 1h close.

One Telegram message per cross, once only. Every cross is reported, and each one
is graded so you can see which came with participation:
  A = volume >= 1.5x the 20-bar average, ADX >= 20, and the 4h EMA50/200 agrees
  B = two of those three
  C = one or none

The workflow runs every 10 minutes, so the same closed 1h candle is seen several
times. ema_cross_1h_state.json remembers what was already sent.
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import ott_scanner as O

STATE_FILE = "ema_cross_1h_state.json"
IST = timezone(timedelta(hours=5, minutes=30))
TOP_N = 30
MIN_QUOTE_VOL = 5_000_000.0
MAX_ALERTS = 20
STOP_ATR = 1.5
REWARD_RISK = 3.0
PARTIAL_R = 2.0


def fmt(px: float) -> str:
    if px >= 1000:
        return "%.2f" % px
    if px >= 1:
        return "%.4f" % px
    if px >= 0.01:
        return "%.5f" % px
    return "%.8f" % px


def universe(cfg: dict) -> list:
    return O.build_universe(cfg["base_url"], TOP_N, MIN_QUOTE_VOL)


def cross_on_bar(c1h: list, c4h: list):
    """Was there an EMA9/20 cross on the newest closed 1h bar?"""
    closes = [c["close"] for c in c1h]
    e9, e20 = O.ema(closes, 9), O.ema(closes, 20)
    i = len(c1h) - 1
    if None in (e9[i], e9[i - 1], e20[i], e20[i - 1]):
        return None
    up = e9[i] > e20[i] and e9[i - 1] <= e20[i - 1]
    down = e9[i] < e20[i] and e9[i - 1] >= e20[i - 1]
    if not (up or down):
        return None
    bar = c1h[i]
    atrs = O.atr(c1h, 14)
    adxs = O.adx_series(c1h, 14)
    a, ax = atrs[i], adxs[i]
    if not a or a <= 0:
        return None
    vols = [c["volume"] for c in c1h]
    avg = sum(vols[i - 20:i]) / 20
    vol_mult = vols[i] / avg if avg > 0 else 0.0

    trend = None
    tc = [c["close"] for c in c4h if c["close_time"] <= bar["close_time"]]
    if len(tc) >= 201:
        f50, f200 = O.ema(tc, 50), O.ema(tc, 200)
        if f50[-1] is not None and f200[-1] is not None:
            trend = "up" if f50[-1] > f200[-1] else "down"

    side = "BUY" if up else "SELL"
    agree = trend is not None and ((side == "BUY") == (trend == "up"))
    checks = [vol_mult >= 1.5, ax is not None and ax >= 20.0, agree]
    grade = "A" if all(checks) else ("B" if sum(checks) == 2 else "C")

    entry = bar["close"]
    dist = STOP_ATR * a
    sign = 1 if side == "BUY" else -1
    return {
        "side": side, "entry": entry,
        "stop": entry - sign * dist,
        "partial": entry + sign * dist * PARTIAL_R,
        "target": entry + sign * dist * REWARD_RISK,
        "vol_mult": vol_mult, "adx": ax, "trend": trend, "grade": grade,
        "bar_close": bar["close_time"],
    }


def message(sym: str, sig: dict) -> str:
    icon = "\U0001F7E2" if sig["side"] == "BUY" else "\U0001F534"
    arrow = "crossed UP" if sig["side"] == "BUY" else "crossed DOWN"
    when = datetime.fromtimestamp(sig["bar_close"] / 1000, IST).strftime("%d %b %H:%M")
    trend = {"up": "up (50>200)", "down": "down (50<200)", None: "n/a"}[sig["trend"]]
    tick = "\u2705" if sig["trend"] and ((sig["side"] == "BUY") == (sig["trend"] == "up")) else "\u274C"
    return "\n".join([
        "%s %s  %s" % (icon, sig["side"], sym),
        "1H EMA 9/20 %s (closed %s IST)" % (arrow, when),
        "",
        "close   %s" % fmt(sig["entry"]),
        "stop    %s" % fmt(sig["stop"]),
        "take 1  %s   (2R)" % fmt(sig["partial"]),
        "target  %s   (3R)" % fmt(sig["target"]),
        "",
        "-" * 24,
        "grade %s   vol %.2fx   adx %s   4h %s %s"
        % (sig["grade"], sig["vol_mult"],
           "%.0f" % sig["adx"] if sig["adx"] is not None else "n/a", trend, tick),
    ])


def main() -> None:
    cfg = dict(O.DEFAULT_CONFIG)
    cfg.update(O.load_config())
    O.set_feed(cfg)
    now = int(time.time() * 1000)
    syms = universe(cfg)
    print("1h cross: %d pairs" % len(syms), flush=True)
    if not syms:
        return

    def work(sym):
        try:
            c1 = O.closed(O.klines(cfg["base_url"], sym, "1h", 500), now)
            if len(c1) < 30:
                return None
            c4 = O.closed(O.klines(cfg["base_url"], sym, "4h", 400), now)
            sig = cross_on_bar(c1, c4)
            return (sym, sig) if sig else None
        except Exception:
            return None

    hits = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for row in pool.map(work, syms):
            if row:
                hits.append(row)

    if not hits:
        print("no cross on the last closed 1h bar", flush=True)
        return

    try:
        state = json.loads(open(STATE_FILE).read())
    except Exception:
        state = {}
    seen = state.get("seen", {})
    fresh = [(s, g) for s, g in hits if "%s@%d" % (s, g["bar_close"]) not in seen]
    print("crosses %d, new %d" % (len(hits), len(fresh)), flush=True)
    if not fresh:
        return

    fresh.sort(key=lambda r: (r[1]["grade"], -r[1]["vol_mult"]))
    token, chat = O.tg_token(), O.tg_chat()
    for sym, sig in fresh[:MAX_ALERTS]:
        text = message(sym, sig)
        print(text, flush=True)
        if token and chat:
            O.send_telegram(token, chat, text)
            seen["%s@%d" % (sym, sig["bar_close"])] = 1
        time.sleep(0.4)

    if token and chat:
        cutoff = now - 7 * 24 * 3600 * 1000
        state["seen"] = {k: v for k, v in seen.items()
                         if k.split("@")[-1].isdigit() and int(k.split("@")[-1]) > cutoff}
        try:
            open(STATE_FILE, "w").write(json.dumps(state, indent=2))
        except Exception as exc:
            print("! state not saved: %s" % exc, flush=True)


if __name__ == "__main__":
    main()
