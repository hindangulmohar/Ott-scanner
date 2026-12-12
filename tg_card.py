#!/usr/bin/env python3
"""One clean card for every alert, the way a Telegram group posts it.

Big coin name on top, then Entry, Target and SL, one per line, with a
blank line between them. No $ signs, no long words. The numbers are the
only thing on their line, so you can copy them straight into the exchange.
"""
from __future__ import annotations

GREEN = "\U0001F7E2"
RED = "\U0001F534"
POINT = "\U0001F449"
DART = "\U0001F3AF"
CROSS = "\u274C"


def num(x):
    """Short, exact number: 91240.5, 1417, 0.099435, 3.282e-06."""
    if x is None:
        return "-"
    if abs(x) >= 1000:
        return ("%.1f" % x).rstrip("0").rstrip(".")
    if abs(x) >= 1:
        return ("%.4f" % x).rstrip("0").rstrip(".")
    return "%.5g" % x


def card(coin, side, entry, targets, stop, notes=None, range_high=None):
    side = side.upper()
    head = "%s %s %s" % (GREEN if side == "LONG" else RED, coin, side)
    entry_txt = num(entry)
    if range_high is not None and range_high != entry:
        entry_txt = "%s - %s" % (num(entry), num(range_high))
    tgts = " - ".join(num(t) for t in targets if t is not None)
    lines = [head, "", "%s Entry : %s" % (POINT, entry_txt),
             "", "%s Target : %s" % (DART, tgts),
             "", "%s SL : %s" % (CROSS, num(stop))]
    for n in (notes or []):
        if n:
            lines.append(n)
    return "\n".join(lines)
