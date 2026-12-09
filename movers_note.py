#!/usr/bin/env python3
"""Morning movers note: one Telegram message a day with the biggest 24h moves.

This is information, not a signal. There is no entry, no stop and no target.
It runs once a day at 08:30 IST, before the trading day, and shows where the
action has been in the last 24 hours on real volume.

Why once a day at 08:30 IST: crypto never closes, so there is no open to look
at. This is the closest thing to a premarket list, and it keeps the note to one
a day instead of a rolling feed.

Usage:
  python movers_note.py              # send if it is the 08:30 IST window
  python movers_note.py --force      # send now, ignore the clock
  python movers_note.py --dry-run    # print, send nothing, keep no state
"""
from __future__ import annotations

import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ott_scanner as O

MOVERS_NOTE_STATE = "movers_note_state.json"
IST = timezone(timedelta(hours=5, minutes=30))

BARS_24H = 48             # 30m bars in a day
MIN_VOL_USD = 2_000_000   # ignore names that barely trade
TOP = 4                   # gainers in the note
BOTTOM = 2                # losers in the note


def load_state(path: str) -> dict:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


def in_window(now_ist: datetime) -> bool:
    return 8 * 60 + 30 <= now_ist.hour * 60 + now_ist.minute < 8 * 60 + 50


def stats(sym: str, cfg: dict, now: int):
    bars = O.closed(O.klines(cfg["base_url"], sym, cfg["signal_interval"], BARS_24H + 6), now)
    if len(bars) < BARS_24H + 1:
        return None
    last = bars[-1]
    start = bars[-BARS_24H - 1]
    if not start["close"] or not last["close"]:
        return None
    change = (last["close"] - start["close"]) / start["close"] * 100.0
    vol = sum(b.get("quote_volume") or 0.0 for b in bars[-BARS_24H:])
    if vol < MIN_VOL_USD:
        return None
    hi = max(b["high"] for b in bars[-BARS_24H:])
    return {
        "symbol": sym,
        "change": change,
        "volume": vol,
        "price": last["close"],
        "below_high": (hi - last["close"]) / hi * 100.0,
    }


def where(r) -> str:
    """Say where the price sits inside its own 24h range. No advice."""
    if r["below_high"] <= 3.0:
        return "sitting at the 24h high"
    if r["below_high"] <= 10.0:
        return "%.1f%% under the 24h high" % r["below_high"]
    return "%.1f%% under the 24h high, a big pullback" % r["below_high"]


def text_for(rows) -> str:
    lines = ["MARKET MOVERS - biggest 24h moves, real volume", ""]
    for r in rows:
        lines.append("%s  %+.1f%%  24h vol $%.1fM" % (r["symbol"], r["change"], r["volume"] / 1e6))
        lines.append("  now %.8g - %s" % (r["price"], where(r)))
        lines.append("")
    lines.append("extremes only - these are not entries, do not chase them")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="Morning movers note")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--state", default=MOVERS_NOTE_STATE)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    now_ist = datetime.now(IST)
    today = now_ist.strftime("%Y-%m-%d")
    state = load_state(args.state)
    if not args.force and not in_window(now_ist):
        print("movers note: outside the 08:30 IST window, nothing to do", flush=True)
        return
    if not args.force and state.get("last") == today:
        print("movers note: already sent today", flush=True)
        return
    if now_ist.weekday() >= 5 and not args.force:
        print("movers note: weekend, nothing to do", flush=True)
        return

    cfg = O.load_config(args.config)
    now = int(time.time() * 1000)
    universe = O.build_universe(cfg["base_url"], cfg["universe_size"],
                                cfg.get("min_quote_volume", 0))
    print("movers note: %d pairs" % len(universe), flush=True)

    workers = max(1, int(cfg.get("workers", 8)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        found = [r for r in pool.map(lambda s: stats(s, cfg, now), universe) if r]

    if not found:
        print("movers note: no data", flush=True)
        return
    up = sorted([r for r in found if r["change"] > 0], key=lambda r: -r["change"])[:TOP]
    down = sorted([r for r in found if r["change"] < 0], key=lambda r: r["change"])[:BOTTOM]
    rows = up + down
    if not rows:
        print("movers note: nothing worth a note", flush=True)
        return

    text = text_for(rows)
    print(text, flush=True)
    if args.dry_run:
        return
    token, chat = O.tg_token(), O.tg_chat()
    if token and chat:
        O.send_telegram(token, chat, text)
        state["last"] = today
        Path(args.state).write_text(json.dumps(state, indent=2))
    else:
        print("movers note: no TG_TOKEN / TG_CHAT_ID, nothing sent", flush=True)


if __name__ == "__main__":
    main()
