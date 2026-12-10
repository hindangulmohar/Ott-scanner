#!/usr/bin/env python3
"""Run the scanner with a green / red light on every alert.

The scanner file itself is left alone. This wrapper changes only the text that
goes to Telegram:

  * the first line starts with a green circle for LONG and a red circle for SHORT
  * a divider line separates the levels from the reason summary

Nothing else about the alert changes, and no chart is drawn.

Usage: python run_scan.py [--dry-run] [--digest] ...
"""
from __future__ import annotations

import sys

import ott_scanner as O

GREEN = "\U0001F7E2"      # green circle
RED = "\U0001F534"        # red circle
DIVIDER = "\u2500" * 24   # thin divider


def style(text: str, side: str) -> str:
    """Add the light and the divider to one formatted alert."""
    lines = text.split("\n")
    if not lines:
        return text
    head = GREEN if side == "LONG" else RED
    if lines[0].startswith(("LONG", "SHORT")):
        lines[0] = "%s %s" % (head, lines[0])
    out = []
    for line in lines:
        if line.startswith("size:") and out:
            j = len(out) - 1
            while j >= 0 and not out[j].strip():
                j -= 1
            if j >= 0 and out[j] != DIVIDER:
                out.insert(j, DIVIDER)
        out.append(line)
    return "\n".join(out).rstrip()


def main() -> None:
    original = O.format_signal

    def wrapped(s, cfg, leverage=None):
        return style(original(s, cfg, leverage), s.get("side", "SHORT"))

    O.format_signal = wrapped
    O.main()


if __name__ == "__main__":
    main()
