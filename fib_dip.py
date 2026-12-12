#!/usr/bin/env python3
"""Fib dip: buy the 0.882 pullback of a big jump, only when the 4h trend is up.

Measured on 45 days of 30m OKX perps (24 pairs, 1:2.5 R:R):
  fib 0.886 + 4h uptrend, filled AT the level : 153 trades, 45% win, +0.37R net
  same setup, entering 30m after the alert   : 121 trades, +0.20R net
  same setup, entering 60m after the alert   : 110 trades, -0.20R net
So the edge lives in the limit order. This file ARMS the level as soon as the
jump is done, before the pullback, so the limit can sit and wait. In the test
only 21% of jumps came back to the level, with a median wait of 4 hours.

180-day check, 38 pairs: depth 0.886 -> 124 levels, 64 filled, +33R (+0.52R each).
depth 0.882 -> 147 levels, 77 filled, +47R (+0.61R each). 0.882 is now in use.

This is a trade idea (limit, stop, target), separate from the main scanner.
It sends at most a few notes a day and never touches the main signals.

Usage:
  python fib_dip.py              # check and send
  python fib_dip.py --dry-run    # print, send nothing, keep no state
"""
from __future__ import annotations

import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import ott_scanner as O

FIB_STATE = "fib_state.json"

DEPTH = 0.882        # retrace depth (was 0.886: 0.882 fills more and pays more)
RR = 2.5             # reward to risk
IMP_BARS = 8         # the jump is measured over these 30m bars (4h)
MAX_WAIT = 24        # the pullback must come within 24 bars (12h)
MIN_MOVE_PCT = 4.0   # the jump must be at least this big
MIN_RANGE_ATR = 2.0  # and at least this many ATRs tall
MIN_RISK_PCT = 0.5   # skip stops too tight to survive fees
MAX_RISK_PCT = 5.0   # skip stops so wide the setup is messy
MAX_DIST_PCT = 10.0  # skip levels too far below price to fill in 12h
COOLDOWN_MS = 12 * 3600 * 1000
NEW_BARS = 2         # only a jump that just finished may be armed


def load_state(path: str) -> dict:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


def trend_up(c4h) -> bool:
    if len(c4h) < 210:
        return False
    closes = [b["close"] for b in c4h]
    e50 = O.ema(closes, 50)
    e200 = O.ema(closes, 200)
    if e50[-1] is None or e200[-1] is None:
        return False
    return c4h[-1]["close"] > e50[-1] > e200[-1]


def check(sym: str, cfg: dict, now: int):
    bars = O.closed(O.klines(cfg["base_url"], sym, cfg["signal_interval"], 140), now)
    if len(bars) < 60:
        return None
    c4h = O.closed(O.klines(cfg["base_url"], sym, cfg["trend_interval"], 320), now)
    if not trend_up(c4h):
        return None
    atrs = O.atr(bars, cfg.get("atr_len", 14))
    last = bars[-1]
    if not last.get("close"):
        return None

    best = None
    # only the last few bars: a jump from hours ago is stale news
    for i in range(len(bars) - 1, max(len(bars) - 1 - NEW_BARS, IMP_BARS), -1):
        a = atrs[i]
        if not a:
            continue
        base_low = min(b["low"] for b in bars[i - IMP_BARS:i + 1])
        hi = max(b["high"] for b in bars[i - 2:i + 1])
        span = hi - base_low
        if base_low <= 0 or span <= 0:
            continue
        if span / base_low * 100.0 < MIN_MOVE_PCT:
            continue
        if span < MIN_RANGE_ATR * a:
            continue
        if bars[i]["close"] < hi - 0.25 * span:      # the jump must end near its high
            continue
        level = base_low + (1.0 - DEPTH) * span
        # what happened after the jump decides if the level is still worth arming
        state_after = "waiting"
        for j in range(i + 1, len(bars)):
            b = bars[j]
            if b["low"] <= level:
                state_after = "filled"                # pullback already came: too late
                break
            if b["close"] > hi:
                state_after = "ran"                   # price ran away: level is dead
                break
            if b["close"] < base_low:
                state_after = "broken"                # structure gone
                break
        if state_after != "waiting":
            continue
        if last["close"] <= level * 1.001:            # already at the level, no room
            continue
        if (last["close"] - level) / level * 100.0 > MAX_DIST_PCT:   # too far to fill
            continue
        stop = base_low - 0.1 * a
        risk = level - stop
        if risk <= 0:
            continue
        target = level + RR * risk
        if last["close"] >= target:                   # the move is already spent
            continue
        risk_pct = risk / level * 100.0
        if not (MIN_RISK_PCT <= risk_pct <= MAX_RISK_PCT):
            continue
        best = {
            "symbol": sym,
            "entry": level,
            "stop": stop,
            "target": target,
            "risk_pct": risk_pct,
            "move_pct": span / base_low * 100.0,
            "cancel_above": hi,
            "distance_pct": (last["close"] - level) / level * 100.0,
            "bar_close_time": bars[i]["close_time"],
            "last": last["close"],
        }
        break
    return best


def text_for(rows) -> str:
    lines = ["FIB DIP - 0.882 limit, 4h trend up", ""]
    for r in rows:
        lines.append(r["symbol"])
        lines.append("  buy limit  %.8g   (-%.1f%% from now)" % (r["entry"], r["distance_pct"]))
        lines.append("  stop       %.8g   (risk %.1f%%)" % (r["stop"], r["risk_pct"]))
        lines.append("  target     %.8g   (1:%.1f)" % (r["target"], RR))
        lines.append("  a +%.1f%% jump, price is still above the level" % r["move_pct"])
        lines.append("  valid 12 hours. cancel it if a 30m closes above %.8g" % r["cancel_above"])
        lines.append("  last price %.8g" % r["last"])
        lines.append("")
    lines.append("put the limit in and let it wait - do not chase")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="Fib pullback limit alert")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--max-per-run", type=int, default=3)
    ap.add_argument("--state", default=FIB_STATE)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = O.load_config(args.config)
    now = int(time.time() * 1000)
    universe = O.build_universe(cfg["base_url"], cfg["universe_size"],
                                cfg.get("min_quote_volume", 0))
    state = load_state(args.state)
    print("fib dip: %d pairs, 4h trend up required" % len(universe), flush=True)

    workers = max(1, int(cfg.get("workers", 8)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        found = [r for r in pool.map(lambda s: check(s, cfg, now), universe) if r]

    fresh = [r for r in found
             if now - int(state.get(r["symbol"], 0)) > COOLDOWN_MS]
    for r in found:
        state[r["symbol"]] = r["bar_close_time"]
    fresh.sort(key=lambda r: -r["move_pct"])
    fresh = fresh[:args.max_per_run]

    if not fresh:
        print("fib dip: no level waiting", flush=True)
    else:
        text = text_for(fresh)
        print(text, flush=True)
        if not args.dry_run:
            token, chat = O.tg_token(), O.tg_chat()
            if token and chat:
                O.send_telegram(token, chat, text)
            else:
                print("fib dip: no TG_TOKEN / TG_CHAT_ID, nothing sent", flush=True)

    if not args.dry_run:
        keep = {k: v for k, v in state.items() if now - int(v) < 14 * 24 * 3600 * 1000}
        Path(args.state).write_text(json.dumps(keep, indent=2))


if __name__ == "__main__":
    main()
