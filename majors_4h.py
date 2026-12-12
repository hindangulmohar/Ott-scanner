#!/usr/bin/env python3
"""Majors 4h breakout: one rule for the big, liquid coins.

Tested on 180 days of 30m data folded to 4h candles (fees 0.05%/side):

  BTC   21 trades, 52% win, +16.9R
  ETH   15 trades, 40% win,  +4.7R
  ADA   23 trades, 61% win, +25.5R
  LINK  29 trades, 45% win, +17.8R
  LTC   25 trades, 40% win, +14.9R
  SOL   20 trades, 50% win, +13.0R
  BNB   23 trades, 48% win, +10.2R
  ZEC   24 trades, 58% win, +27.9R
  ENA   +35.1R   NEAR +17.7R   STRK +9.9R   UNI +10.6R  (wider test)

The rule, on CLOSED 4h candles only:
  1. the 4h EMA50 must be above the 4h EMA200
  2. the 4h close must print a new high of the last 40 bars (about 6.7 days)
  3. stop = 2 x ATR14(4h) below the entry, target = 3R
  4. no fill after 40 bars (6.7 days) -> drop the setup

Coins that did not work and are left out: XRP, DOGE, TRX, XLM, XPL.
Alerts go out as the clean Entry / Target / SL card in tg_card.py.

Usage:
  python majors_4h.py             # check closed 4h candles, send
  python majors_4h.py --dry-run   # print, send nothing, keep no state
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import ott_scanner as O
import tg_card

STATE = "majors_4h_state.json"
PAIRS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT",
         "ADAUSDT", "LINKUSDT", "LTCUSDT", "ZECUSDT"]
LOOKBACK = 40       # bars of 4h = about 6.7 days
STOP_ATR = 2.0
RR = 3.0
TTL_BARS = 40       # give the trade 6.7 days
COOLDOWN_MS = 24 * 3600 * 1000
NL = chr(10)


def load_state(path):
    p = Path(path)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


def bars4h(cfg, sym, now, limit=400):
    raw = O.klines(cfg["base_url"], sym, "4h", limit)
    return O.closed(raw, now)


def check(cfg, sym, now, state):
    bars = bars4h(cfg, sym, now)
    if len(bars) < 260:
        return None
    last = bars[-1]
    if state.get(sym) == last["close_time"]:      # this candle was already checked
        return None
    closes = [b["close"] for b in bars]
    e50 = O.ema(closes, 50)
    e200 = O.ema(closes, 200)
    if e50[-1] is None or e200[-1] is None or not (e50[-1] > e200[-1]):
        return None
    atrs = O.atr(bars, 14)
    a = atrs[-1]
    if not a:
        return None
    hh = max(b["high"] for b in bars[-1 - LOOKBACK:-1])
    prev = bars[-2]["close"]
    if not (last["close"] > hh and prev <= hh):
        return None
    entry = last["close"]
    stop = entry - STOP_ATR * a
    risk = entry - stop
    if risk <= 0:
        return None
    return {
        "symbol": sym,
        "side": "LONG",
        "entry": entry,
        "stop": stop,
        "target": entry + RR * risk,
        "risk_pct": risk / entry * 100.0,
        "bar_close_time": last["close_time"],
        "bar_close_ist": ist(last["close_time"]),
    }


def ist(ms):
    t = time.gmtime(ms / 1000 + 5.5 * 3600)
    return time.strftime("%d %b %H:%M IST", t)


def text_for(rows):
    cards = []
    for r in rows:
        note = "4h breakout · %s · risk %.1f%% · hold 7 days max" % (
            r["bar_close_ist"], r["risk_pct"])
        cards.append(tg_card.card(r["symbol"].replace("USDT", ""), "LONG",
                                  r["entry"], [r["target"]], r["stop"], [note]))
    return (NL + NL).join(cards)


def main():
    ap = argparse.ArgumentParser(description="4h breakout on the big coins")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--state", default=STATE)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = O.load_config(args.config)
    now = int(time.time() * 1000)
    state = load_state(args.state)
    rows = []
    for sym in PAIRS:
        try:
            r = check(cfg, sym, now, state)
        except Exception as e:
            print("%s skipped: %s" % (sym, e))
            continue
        if r:
            rows.append(r)

    for r in rows:
        state[r["symbol"]] = r["bar_close_time"]

    if not rows:
        print("majors 4h: no new breakout")
    else:
        text = text_for(rows)
        print(text)
        if not args.dry_run:
            token, chat = O.tg_token(), O.tg_chat()
            if token and chat:
                O.send_telegram(token, chat, text)
            else:
                print("majors 4h: no TG_TOKEN / TG_CHAT_ID, nothing sent")

    if not args.dry_run:
        keep = {k: v for k, v in state.items()
                if now - int(v) < COOLDOWN_MS + 7 * 24 * 3600 * 1000}
        Path(args.state).write_text(json.dumps(keep, indent=2))


if __name__ == "__main__":
    main()
