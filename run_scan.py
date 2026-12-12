#!/usr/bin/env python3
"""Run the scanner, and put every alert in the clean card layout.

The scanner file itself is left alone. This wrapper does two things:

  1. blocks every SHORT when config has "allow_shorts": false
  2. sends the text in the clean card layout from tg_card.py

  🟢 BTC LONG

  👉 Entry : 91240.5

  🎯 Target : 94121.1 - 95561.4

  ❌ SL : 89800.2
  30m · score 93 · take half at first target

The short block goes through state.allows(), which is the gate the scan loop
uses before it records or sends anything. A blocked short never becomes an
alert and never enters state.json.

Usage: python run_scan.py [--dry-run] [--digest] ...
"""
from __future__ import annotations

import sys

import ott_scanner as O
import tg_card


def long_only() -> None:
    """Block every SHORT when config says allow_shorts is false."""
    original = O.State.allows

    def allows(self, symbol, side, bar_close_time, bar_ms, cfg):
        if side == "SHORT" and not cfg.get("allow_shorts", True):
            return False
        return original(self, symbol, side, bar_close_time, bar_ms, cfg)

    O.State.allows = allows


def card_for(s, cfg, leverage=None):
    partial_r = float(cfg.get("partial_at_r", 2.0))
    risk = abs(s["entry"] - s["stop"])
    if s["side"] == "LONG":
        partial = s["entry"] + risk * partial_r
    else:
        partial = s["entry"] - risk * partial_r
    targets = [partial, s.get("target")]
    score = s.get("score")
    engine = s.get("engine", "breakout")
    bits = ["30m"]
    if score is not None:
        bits.append("score %.0f" % score)
    if engine == "momentum":
        bits.append("volume spike")
    note = " · ".join(bits) + " · take half at first target"
    return tg_card.card(s["symbol"].replace("USDT", ""), s["side"],
                        s["entry"], targets, s["stop"], [note])


def main() -> None:
    long_only()
    original = O.format_signal

    def wrapped(s, cfg, leverage=None):
        try:
            return card_for(s, cfg, leverage)
        except Exception:
            return original(s, cfg, leverage)

    O.format_signal = wrapped
    sys.argv = [sys.argv[0]] + sys.argv[1:]
    O.main()


if __name__ == "__main__":
    main()
