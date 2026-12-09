#!/usr/bin/env python3
"""OTT heads-up: a pair turns green on OTT while our rule still blocks it.

Information only. No entry, no stop, no target. One short line per pair, so he
can open the chart and decide for himself.

The OTT is KivancOzbilgic's "Optimized Trend Tracker" (VAR moving average,
period 2, percent 1.4), coded here to match his TradingView Pine exactly.
The indicator reads its own line 2 bars back, so a flip on the closed candle is
already a little late - treat it as a heads-up, never as an entry.

Usage:
  python ott_note.py               # normal run inside the workflow
  python ott_note.py --dry-run     # print only, keep no state
  python ott_note.py --feed binance --dry-run
"""
from __future__ import annotations

import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ott_scanner as O

OTT_NOTE_STATE = "ott_note_state.json"
IST = timezone(timedelta(hours=5, minutes=30))

TOP_PAIRS = 40        # heavy: each pair needs 30m and 4h candles plus our full rule
MAX_LINES = 6         # never more than this many lines in one note
OTT_PERIOD = 2
OTT_PERCENT = 1.4


def load_state(path: str) -> dict:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


def ott_line(closes, period: int = OTT_PERIOD, pct: float = OTT_PERCENT):
    """The OTT line and the VAR moving average behind it, from the Pine script."""
    n = len(closes)
    if n < 12:
        return None, None
    alpha = 2.0 / (period + 1)
    ma = [0.0] * n
    for i in range(n):
        if i < 9:
            ma[i] = closes[i]
            continue
        up = sum(max(closes[j] - closes[j - 1], 0.0) for j in range(i - 8, i + 1))
        dn = sum(max(closes[j - 1] - closes[j], 0.0) for j in range(i - 8, i + 1))
        cmo = 0.0 if (up + dn) == 0 else (up - dn) / (up + dn)
        w = alpha * abs(cmo)
        ma[i] = w * closes[i] + (1 - w) * ma[i - 1]

    band = [m * pct * 0.01 for m in ma]
    long_stop = [0.0] * n
    short_stop = [0.0] * n
    for i in range(n):
        ls, ss = ma[i] - band[i], ma[i] + band[i]
        lsp = long_stop[i - 1] if i > 0 else ls
        ssp = short_stop[i - 1] if i > 0 else ss
        long_stop[i] = max(ls, lsp) if ma[i] > lsp else ls
        short_stop[i] = min(ss, ssp) if ma[i] < ssp else ss

    direction = 1
    out = [0.0] * n
    for i in range(n):
        if i > 0:
            lsp, ssp = long_stop[i - 1], short_stop[i - 1]
            if direction == -1 and ma[i] > ssp:
                direction = 1
            elif direction == 1 and ma[i] < lsp:
                direction = -1
        mt = long_stop[i] if direction == 1 else short_stop[i]
        out[i] = mt * (200 + pct) / 200 if ma[i] > mt else mt * (200 - pct) / 200
    return ma, out


def green_flip(closes) -> bool:
    """True when the colour turns green on the newest closed candle (OTT[2] > OTT[3])."""
    ma, line = ott_line(closes)
    if line is None or len(line) < 5:
        return False
    now_green = line[-3] > line[-4]
    was_green = line[-4] > line[-5]
    return now_green and not was_green


def ott_green(closes) -> bool:
    ma, line = ott_line(closes)
    if line is None:
        return False
    return line[-3] > line[-4]


def check(sym: str, cfg: dict, now: int):
    """One pair: did it just turn green, and is our own rule still quiet?"""
    try:
        bars = O.closed(O.klines(cfg["base_url"], sym, cfg["signal_interval"], 500), now)
        bars4 = O.closed(O.klines(cfg["base_url"], sym, cfg["trend_interval"], 400), now)
    except Exception:
        return None
    if len(bars) < 120 or len(bars4) < 60:
        return None
    closes = [b["close"] for b in bars]
    if not green_flip(closes):
        return None
    # our rule: if it fires a LONG here, the normal scanner already alerted
    try:
        sig = O.signal_at(bars, bars4, len(bars) - 1, cfg)
    except Exception:
        sig = None
    if sig and sig.get("side") == "LONG":
        return None
    bar = bars[-1]
    return {
        "symbol": sym,
        "close": bar["close"],
        "close_time": bar["close_time"],
        "green_4h": ott_green([b["close"] for b in bars4]),
        "bar_high": bar["high"],
        "bar_low": bar["low"],
    }


def text_for(rows) -> str:
    lines = ["OTT HEADS-UP - trend turning, no trade plan", ""]
    for r in rows:
        when = datetime.fromtimestamp(r["close_time"] / 1000, IST).strftime("%H:%M")
        lines.append("%s  %.8g   turned green on OTT 30m at %s IST"
                     % (r["symbol"], r["close"], when))
        lines.append("   4h OTT: %s.  Our rule: still blocked (needs volume, ADX, 4h trend)."
                     % ("green too" if r["green_4h"] else "still red"))
    lines.append("")
    lines.append("no entry, no stop - open the chart and decide yourself")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="OTT green-flip heads-up")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--state", default=OTT_NOTE_STATE)
    ap.add_argument("--feed", default=None, help="override the feed (okx or binance)")
    ap.add_argument("--pairs", type=int, default=TOP_PAIRS)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = O.load_config(args.config)
    if args.feed:
        cfg["feed"] = args.feed
    O.set_feed(cfg)
    now = int(time.time() * 1000)

    universe = O.build_universe(cfg["base_url"], args.pairs,
                                cfg.get("min_quote_volume", 0))
    print("ott note: %d pairs" % len(universe), flush=True)
    if not universe:
        print("ott note: empty universe, nothing to do", flush=True)
        return

    state = load_state(args.state)
    seen = state.get("seen", {})
    workers = max(1, int(cfg.get("workers", 8)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        found = [r for r in pool.map(lambda s: check(s, cfg, now), universe) if r]

    fresh = []
    for r in found:
        key = "%s@%d" % (r["symbol"], r["close_time"])
        if key in seen:
            continue
        r["key"] = key
        fresh.append(r)

    if not fresh:
        print("ott note: no fresh green flips", flush=True)
        return
    fresh.sort(key=lambda r: r["symbol"])
    rows = fresh[:MAX_LINES]
    text = text_for(rows)
    print(text, flush=True)
    if args.dry_run:
        return

    token, chat = O.tg_token(), O.tg_chat()
    if token and chat:
        O.send_telegram(token, chat, text)
    else:
        print("ott note: no TG_TOKEN / TG_CHAT_ID, nothing sent", flush=True)
        return

    cutoff = now - 3 * 24 * 3600 * 1000
    state["seen"] = {k: v for k, v in seen.items()
                     if k.split("@")[-1].isdigit() and int(k.split("@")[-1]) > cutoff}
    for r in rows:
        state["seen"][r["key"]] = r["close_time"]
    Path(args.state).write_text(json.dumps(state, indent=2))


if __name__ == "__main__":
    main()
