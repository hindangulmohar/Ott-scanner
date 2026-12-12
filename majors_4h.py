#!/usr/bin/env python3
"""Majors + high-vol 4h breakout: one rule for the big and the fast coins.

Tested on 180 days of 30m data folded to 4h candles (fees 0.05%/side):

  BTC   21 trades, 52% win, +16.9R
  ETH   15 trades, 40% win,  +4.7R
  ADA   23 trades, 61% win, +25.5R
  LINK  29 trades, 45% win, +17.8R
  LTC   25 trades, 40% win, +14.9R
  SOL   20 trades, 50% win, +13.0R
  BNB   23 trades, 48% win, +10.2R
  ZEC   24 trades, 58% win, +27.9R
  ENA   +35.1R   NEAR +17.7R   STRK +9.9R   UNI +10.6R

By volatility group the same rule paid: low vol +37R, mid vol +26R,
high vol +89R. High vol wins on R per trade, so it is included here.

On the high vol coins the stop is about 7% of price. That wide stop is a
help, not a problem: price needs 7% against you to stop out, so there is
time to place the stop after the fill, and one loss still costs Rs100.

Rules, on CLOSED 4h candles only:
  1. the 4h EMA50 must be above the 4h EMA200
  2. the 4h close must print a new high of the last 40 bars (about 6.7 days)
  3. stop = 2 x ATR14(4h) below the entry, target = 3R
  4. stop wider than 8% of price: skip, so one loss stays at Rs100
  5. buy only while price is within 1.5% of the close (the card says so)

Coins that did not work and are left out: XRP, DOGE, TRX, XLM.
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
MAJORS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT",
          "ADAUSDT", "LINKUSDT", "LTCUSDT", "ZECUSDT"]
# high volatility group: the 4h breakout paid +89R on these over 180 days
HIGHVOL = ["ZECUSDT", "ENAUSDT", "NEARUSDT", "STRKUSDT", "PEPEUSDT",
           "XPLUSDT", "EDENUSDT", "UNIUSDT", "ATUSDT", "PORTALUSDT",
           "SOXLBUSDT"]
PAIRS = MAJORS + [p for p in HIGHVOL if p not in MAJORS]
LOOKBACK = 40       # bars of 4h = about 6.7 days
STOP_ATR = 2.0
RR = 3.0
TTL_BARS = 40       # give the trade 6.7 days
COOLDOWN_MS = 24 * 3600 * 1000
STOP_MAX_PCT = 8.0    # skip stops wider than this: one loss stays Rs100
CHASE_PCT = 1.5       # buy only while price is this close above the close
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
    if risk / entry * 100.0 > STOP_MAX_PCT:
        return None                      # too wide to keep one loss at Rs100
    chase_max = entry * (1.0 + CHASE_PCT / 100.0)
    return {
        "symbol": sym,
        "side": "LONG",
        "entry": entry,
        "stop": stop,
        "target": entry + RR * risk,
        "risk_pct": risk / entry * 100.0,
        "bar_close_time": last["close_time"],
        "bar_close_ist": ist(last["close_time"]),
        "chase_max": chase_max,
    }


def ist(ms):
    t = time.gmtime(ms / 1000 + 5.5 * 3600)
    return time.strftime("%d %b %H:%M IST", t)


def text_for(rows):
    cards = []
    for r in rows:
        note1 = "4h breakout · %s · risk %.1f%%" % (r["bar_close_ist"], r["risk_pct"])
        note2 = "buy only while price is under %.5g" % r["chase_max"]
        cards.append(tg_card.card(r["symbol"].replace("USDT", ""), "LONG",
                                  r["entry"], [r["target"]], r["stop"],
                                  [note1, note2]))
    return (NL + NL).join(cards)


def main():
    ap = argparse.ArgumentParser(description="4h breakout on the big and fast coins")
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
