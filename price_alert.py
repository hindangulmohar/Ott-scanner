#!/usr/bin/env python3
"""One-off price alerts: text once when a pair reaches a level you asked for.

Levels live in LEVELS below. Each one fires once and is then remembered in
price_alerts_state.json, so a level never repeats itself.

A level fires on the first price seen at or past it:
  "up"   -> alert when price reaches the level or goes above it
  "down" -> alert when price reaches the level or falls below it

Price comes from OKX perpetuals first (that is where the small caps trade), and
from Binance spot if OKX does not list the pair.

Usage:
  python price_alert.py            # normal run, sends and remembers
  python price_alert.py --dry-run  # print, send nothing, keep no state
"""
from __future__ import annotations

import argparse
import json
import urllib.request
from pathlib import Path

import ott_scanner as O

STATE_FILE = "price_alerts_state.json"
UA = {"User-Agent": "Mozilla/5.0"}

# symbol: (level, direction)
LEVELS = {
    "PONS": (0.15, "up"),
    "ETH": (1435, "up"),
}


def okx_price(base: str) -> float | None:
    url = "https://www.okx.com/api/v5/market/ticker?instId=%s-USDT-SWAP" % base
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode())
        rows = data.get("data") or []
        if rows:
            return float(rows[0]["last"])
    except Exception:
        pass
    return None


def binance_price(base: str) -> float | None:
    url = "https://data-api.binance.vision/api/v3/ticker/price?symbol=%sUSDT" % base
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode())
        return float(data["price"])
    except Exception:
        return None


def price_of(base: str) -> float | None:
    return okx_price(base) or binance_price(base)


def fmt(px: float) -> str:
    if px >= 1000:
        return "%.2f" % px
    if px >= 1:
        return "%.4f" % px
    if px >= 0.01:
        return "%.5f" % px
    return "%.8f" % px


def load_state(path: str) -> dict:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


def main() -> None:
    ap = argparse.ArgumentParser(description="One-off price level alerts")
    ap.add_argument("--state", default=STATE_FILE)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    state = load_state(args.state)
    fired = state.get("fired", {})
    sent = 0
    for base, (level, direction) in LEVELS.items():
        key = "%s@%g" % (base, level)
        if key in fired:
            continue
        px = price_of(base)
        if px is None:
            print("%s: no price yet" % base, flush=True)
            continue
        hit = px >= level if direction == "up" else px <= level
        print("%s %s level %s -> %s" % (base, fmt(px), fmt(level),
                                        "HIT" if hit else "waiting"), flush=True)
        if not hit:
            continue
        text = ("%s reached %s - your level was %s.\n"
                "That is the only alert for this level, it will not repeat."
                % (base, fmt(px), fmt(level)))
        print(text, flush=True)
        if not args.dry_run:
            token, chat = O.tg_token(), O.tg_chat()
            if token and chat:
                if O.send_telegram(token, chat, text):
                    fired[key] = px
                    sent += 1
            else:
                print("no TG_TOKEN / TG_CHAT_ID, nothing sent", flush=True)
        else:
            sent += 1

    if sent and not args.dry_run:
        state["fired"] = fired
        Path(args.state).write_text(json.dumps(state, indent=2))
    print("done, %d alert(s)" % sent, flush=True)


if __name__ == "__main__":
    main()
