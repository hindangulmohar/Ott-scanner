#!/usr/bin/env python3
"""Big-mover watch: one short Telegram note when a pair jumps in a single 30m candle.

This is NOT a trade signal. There is no entry, no stop and no target - it exists
only so a violent move is not invisible just because the setup gates (no-chase,
range break, score) correctly refused to trade it.

Defaults: 12% move in one closed 30m candle, on at least 2x normal volume.
Measured on 45 days: a 12% candle happens about 0.5 times a day per 24 pairs,
so on the full universe this is roughly one to two notes a day.

Usage:
  python mover_alert.py              # check and send
  python mover_alert.py --dry-run    # print, send nothing, keep no state
"""
from __future__ import annotations

import argparse
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import ott_scanner as O

MOVERS_STATE = "movers_state.json"


def load_state(path: str) -> dict:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


def check(sym: str, cfg: dict, min_move: float, vol_mult: float, now: int):
    bars = O.closed(O.klines(cfg["base_url"], sym, cfg["signal_interval"], 60), now)
    if len(bars) < 25:
        return None
    bar = bars[-1]
    o, c = bar["open"], bar["close"]
    if not o or not c:
        return None
    move = (c - o) / o * 100.0
    if abs(move) < min_move:
        return None
    base_vol = sum(b["volume"] for b in bars[-21:-1]) / 20.0
    if base_vol <= 0:
        return None
    ratio = bar["volume"] / base_vol
    if ratio < vol_mult:
        return None
    return {
        "symbol": sym, "move": move, "open": o, "close": c,
        "ratio": ratio, "bar_close_time": bar["close_time"],
    }


def text_for(rows, cfg) -> str:
    head = "BIG MOVER - %s candle" % O.ist_str(rows[0]["bar_close_time"], "%d %b %H:%M")
    lines = [head, ""]
    for r in rows:
        lines.append("%s  %+.1f%%   %.8g -> %.8g" % (r["symbol"], r["move"], r["open"], r["close"]))
        lines.append("   volume %.1fx its 20-candle average" % r["ratio"])
    lines += ["", "no entry, no stop, not a signal - just so you can see it happen"]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="Alert on violent single-candle moves")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--min-move", type=float,
                    default=float(os.environ.get("MOVER_MIN_PCT", 12.0)))
    ap.add_argument("--volume", type=float,
                    default=float(os.environ.get("MOVER_VOLUME", 2.0)))
    ap.add_argument("--max-per-run", type=int, default=3)
    ap.add_argument("--state", default=MOVERS_STATE)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = O.load_config(args.config)
    now = int(time.time() * 1000)
    universe = O.build_universe(cfg["base_url"], cfg["universe_size"],
                                cfg.get("min_quote_volume", 0))
    state = load_state(args.state)
    print("movers: %d pairs, threshold %.1f%%, volume %.1fx" %
          (len(universe), args.min_move, args.volume), flush=True)

    workers = max(1, int(cfg.get("workers", 8)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        found = [r for r in pool.map(
            lambda s: check(s, cfg, args.min_move, args.volume, now), universe) if r]

    fresh = [r for r in found if state.get(r["symbol"]) != r["bar_close_time"]]
    for r in found:
        state[r["symbol"]] = r["bar_close_time"]
    fresh.sort(key=lambda r: -abs(r["move"]))
    fresh = fresh[:args.max_per_run]

    if not fresh:
        print("movers: nothing new", flush=True)
    else:
        text = text_for(fresh, cfg)
        print(text, flush=True)
        if not args.dry_run:
            token, chat = O.tg_token(), O.tg_chat()
            if token and chat:
                O.send_telegram(token, chat, text)
            else:
                print("movers: no TG_TOKEN / TG_CHAT_ID, nothing sent", flush=True)

    if not args.dry_run:
        pruned = {k: v for k, v in state.items() if now - v < 7 * 24 * 3600 * 1000}
        Path(args.state).write_text(json.dumps(pruned, indent=2))


if __name__ == "__main__":
    main()
