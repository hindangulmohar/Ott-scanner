#!/usr/bin/env python3
"""Signal tracker: follow every alert the scanner sends, and score it.

The scanner tells you what it likes. It never tells you what happened next.
This file does that, for both engines, on the real market:

  * main scanner signals (breakout / momentum, from state.json __setups__)
  * fib dip limit alerts (0.886 level, from fib_state.json)

Every alert gets one row in signal_ledger.json with its levels. On each run
the row is moved forward from real 30m candles:

  waiting   -> the limit has not been touched yet
  filled    -> price touched the entry; a trade exists
  win       -> the target was reached          (+R, from the levels)
  loss      -> the stop was hit                (-1R)
  timeout   -> neither stop nor target in time (R at last close)
  expired   -> 12h passed and the limit never filled (no trade)
  dead      -> price closed the wrong way before the fill (no trade)

So a missed alert is counted as a miss, not hidden.

Usage:
  python signal_tracker.py                 # update the ledger, print a summary
  python signal_tracker.py --note          # update, then send the scoreboard
  python signal_tracker.py --dry-run       # replay 180 days of 30m data, send nothing
"""
from __future__ import annotations

import argparse
import collections
import glob
import json
import time
from pathlib import Path

import ott_scanner as O
import fib_dip as F

LEDGER = "signal_ledger.json"
NL = chr(10)
FIB_TTL_BARS = 96          # 48h after a fill
MAIN_TTL_BARS = 96
FIB_WAIT_BARS = 24         # 12h for the limit to fill


def load_json(path, default):
    p = Path(path)
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def save_json(path, obj):
    Path(path).write_text(json.dumps(obj, indent=1, sort_keys=True))


def key_of(row):
    return "%s|%s|%s|%.8g" % (row["engine"], row["symbol"], row.get("side", "LONG"), row["entry"])


def fib_rows(state, cfg, now, skip=None):
    """Rebuild the exact levels fib_dip.py armed, from fib_state.json."""
    skip = skip or set()
    out = []
    for sym, ct in state.items():
        if (sym, ct) in skip:
            continue
        try:
            bars = O.closed(O.klines(cfg["base_url"], sym, cfg["signal_interval"], 200), now)
        except Exception:
            continue
        idx = None
        for i, b in enumerate(bars):
            if b["close_time"] == ct:
                idx = i
                break
        if idx is None or idx - F.IMP_BARS < 0:
            continue
        atrs = O.atr(bars, cfg.get("atr_len", 14))
        a = atrs[idx]
        if not a:
            continue
        base_low = min(b["low"] for b in bars[idx - F.IMP_BARS:idx + 1])
        hi = max(b["high"] for b in bars[idx - 2:idx + 1])
        span = hi - base_low
        if base_low <= 0 or span <= 0:
            continue
        level = base_low + (1.0 - F.DEPTH) * span
        stop = base_low - 0.1 * a
        risk = level - stop
        if risk <= 0:
            continue
        out.append({
            "engine": "fib",
            "symbol": sym,
            "side": "LONG",
            "entry": level,
            "stop": stop,
            "target": level + F.RR * risk,
            "created_ms": ct,
            "arm_low": base_low,
            "cancel_above": hi,
            "status": "waiting",
        })
    return out


def main_rows(state):
    """Every setup the main scanner recorded, with its own levels."""
    out = []
    for s in state.get("__setups__", []):
        if not all(k in s for k in ("entry", "stop", "target", "symbol", "side")):
            continue
        st = s.get("status", "open")
        if st == "stopped":
            row_status = "loss"
        elif st in ("target", "win"):
            row_status = "win"
        elif st == "filled":
            row_status = "filled"
        else:
            row_status = "waiting"
        entry, stop, tgt = float(s["entry"]), float(s["stop"]), float(s["target"])
        risk = abs(entry - stop)
        row = {
            "engine": s.get("engine", "main"),
            "symbol": s["symbol"],
            "side": s["side"],
            "entry": entry,
            "stop": stop,
            "target": tgt,
            "created_ms": int(s.get("created", 0)),
            "filled_ms": int(s.get("filled_at", 0)) or None,
            "status": row_status,
        }
        if risk > 0 and row_status == "loss":
            row["r"] = -1.0
        elif risk > 0 and row_status == "win":
            row["r"] = round(abs(tgt - entry) / risk, 2)
        out.append(row)
    return out


def advance(row, bars, now):
    """Move one row forward using closed 30m bars. Stops at the first event."""
    if row["status"] not in ("waiting", "filled"):
        return row

    start = row.get("created_ms") or 0
    px = [b for b in bars if b["close_time"] > start]
    if not px:
        return row

    entry, stop, tgt = row["entry"], row["stop"], row["target"]
    long_side = row.get("side", "LONG") == "LONG"
    risk = (entry - stop) if long_side else (stop - entry)

    if row["engine"] == "fib":
        if row["status"] == "waiting":
            for n, b in enumerate(px):
                if n >= FIB_WAIT_BARS:
                    row["status"] = "expired"
                    row["closed_ms"] = b["close_time"]
                    return row
                if b["close"] > row["cancel_above"]:
                    row["status"] = "dead"
                    row["closed_ms"] = b["close_time"]
                    return row
                if b["close"] < row["arm_low"]:
                    row["status"] = "dead"
                    row["closed_ms"] = b["close_time"]
                    return row
                if b["low"] <= entry:
                    row["status"] = "filled"
                    row["filled_ms"] = b["close_time"]
                    return finish(row, px[n:], risk, long_side)
            return row
        rest = [b for b in px if b["close_time"] >= (row.get("filled_ms") or 0)]
        return finish(row, rest, risk, long_side)

    rest = px if row.get("filled_ms") is None else [b for b in px if b["close_time"] >= row["filled_ms"]]
    return finish(row, rest, risk, long_side)


def finish(row, bars, risk, long_side):
    """Walk after the fill: stop, target, or time out."""
    if risk <= 0:
        row["status"] = "dead"
        return row
    rr = abs(row["target"] - row["entry"]) / risk
    for n, b in enumerate(bars):
        if n >= MAIN_TTL_BARS:
            row["status"] = "timeout"
            move = (b["close"] - row["entry"]) if long_side else (row["entry"] - b["close"])
            row["r"] = round(move / risk, 2)
            row["closed_ms"] = b["close_time"]
            return row
        hit_stop = b["low"] <= row["stop"] if long_side else b["high"] >= row["stop"]
        hit_tgt = b["high"] >= row["target"] if long_side else b["low"] <= row["target"]
        if hit_stop:
            row["status"] = "loss"
            row["r"] = -1.0
            row["closed_ms"] = b["close_time"]
            return row
        if hit_tgt:
            row["status"] = "win"
            row["r"] = round(rr, 2)
            row["closed_ms"] = b["close_time"]
            return row
    if row["status"] == "filled" and bars:
        row["status"] = "timeout"
        move = (bars[-1]["close"] - row["entry"]) if long_side else (row["entry"] - bars[-1]["close"])
        row["r"] = round(move / risk, 2)
        row["closed_ms"] = bars[-1]["close_time"]
    return row


def scoreboard(ledger, days=7):
    cut = int(time.time() * 1000) - days * 24 * 3600 * 1000
    rows = [r for r in ledger.values() if (r.get("created_ms") or 0) >= cut]
    if not rows:
        return "signal tracker: no signals in the last %d days" % days

    def block(name, sel):
        if not sel:
            return ""
        done = [r for r in sel if r.get("status") in ("win", "loss", "timeout")]
        wins = [r for r in done if r.get("status") == "win"]
        losses = [r for r in done if r.get("status") == "loss"]
        missed = [r for r in sel if r.get("status") in ("expired", "dead", "waiting")]
        total = sum((r.get("r") or 0) for r in done)
        line = "%s: %d alerts, %d filled (%.0f%%)" % (
            name, len(sel), len(done), 100.0 * len(done) / len(sel))
        if done:
            line += ", %d win / %d loss, %+.1fR" % (len(wins), len(losses), total)
        if missed:
            line += NL + "  not filled: %d" % len(missed)
        return line

    parts = []
    for name, want_fib in (("Main", False), ("Fib dip", True)):
        sel = [r for r in rows if (r["engine"] == "fib") == want_fib]
        b = block(name, sel)
        if b:
            parts.append(b)
    return ("SIGNALS, LAST %d DAYS" % days) + NL + NL.join(parts)


def run_live(cfg):
    now = int(time.time() * 1000)
    ledger = load_json(LEDGER, {})
    state = load_json(cfg.get("state_file", "state.json"), {})
    fib_state = load_json(F.FIB_STATE, {})

    seen = set((r["symbol"], r.get("created_ms")) for r in ledger.values() if r.get("engine") == "fib")
    try:
        fresh = fib_rows(fib_state, cfg, now, seen)
    except Exception as e:
        print("fib rows skipped: %s" % e)
        fresh = []
    fresh += main_rows(state)

    for row in fresh:
        k = key_of(row)
        if k not in ledger:
            ledger[k] = row
            ledger[k]["first_seen"] = now

    cache = {}
    for k, row in ledger.items():
        if row.get("status") not in ("waiting", "filled"):
            continue
        sym = row["symbol"]
        if sym not in cache:
            try:
                cache[sym] = O.closed(O.klines(cfg["base_url"], sym, cfg["signal_interval"], 300), now)
            except Exception:
                cache[sym] = []
        if cache[sym]:
            advance(row, cache[sym], now)

    keep = int(time.time() * 1000) - 30 * 24 * 3600 * 1000
    ledger = {k: v for k, v in ledger.items() if (v.get("created_ms") or 0) >= keep}

    save_json(LEDGER, ledger)
    print(scoreboard(ledger))
    return ledger


def atr_series(k, n=14):
    tr = [0.0]
    for i in range(1, len(k)):
        tr.append(max(k[i][2] - k[i][3], abs(k[i][2] - k[i - 1][4]), abs(k[i][3] - k[i - 1][4])))
    o = [None] * len(k)
    if len(k) <= n:
        return o
    s = sum(tr[1:n + 1]) / n
    o[n] = s
    for i in range(n + 1, len(k)):
        s = (s * (n - 1) + tr[i]) / n
        o[i] = s
    return o


def ema_series(v, n):
    k = 2.0 / (n + 1)
    out = [None] * len(v)
    s = 0.0
    e = None
    for i, x in enumerate(v):
        if i < n - 1:
            s += x
            continue
        if i == n - 1:
            s += x
            e = s / n
            out[i] = e
            continue
        e = x * k + e * (1 - k)
        out[i] = e
    return out


def trend_4h(k):
    n = len(k)
    h4 = []
    for i in range(0, n, 8):
        ch = k[i:i + 8]
        if len(ch) < 8:
            break
        h4.append((ch[-1][0] + 1800000 - 1, ch[-1][4]))
    c = [x[1] for x in h4]
    e50 = ema_series(c, 50)
    e200 = ema_series(c, 200)
    out = [None] * n
    j = -1
    for i in range(n):
        bt = k[i][0] + 1800000 - 1
        while j + 1 < len(h4) and h4[j + 1][0] <= bt:
            j += 1
        if j >= 0 and e50[j] is not None and e200[j] is not None:
            out[i] = (c[j] > e50[j] > e200[j])
    return out


def dry_run():
    files = sorted(glob.glob("data/k6/*.json"))
    if not files:
        files = sorted(glob.glob("../paper/data/k6/*.json"))
    if not files:
        print("dry run: no stored data found")
        return
    arms = filled = 0
    outcomes = collections.Counter()
    rs = []
    miss_target = 0
    for fp in files:
        k = json.load(open(fp))
        if len(k) < 2300:
            continue
        a = atr_series(k, 14)
        tr = trend_4h(k)
        n = len(k)
        i = 400
        while i < n - 2:
            if not tr[i] or not a[i]:
                i += 1
                continue
            lvl = None
            for b in range(i, max(i - 2, F.IMP_BARS), -1):
                if b - F.IMP_BARS < 0:
                    continue
                base_low = min(k[x][3] for x in range(b - F.IMP_BARS, b + 1))
                hi = max(k[x][2] for x in range(b - 2, b + 1))
                span = hi - base_low
                if base_low <= 0 or span <= 0:
                    continue
                if span / base_low * 100 < F.MIN_MOVE_PCT:
                    continue
                if span < F.MIN_RANGE_ATR * a[b]:
                    continue
                if k[b][4] < hi - 0.25 * span:
                    continue
                level = base_low + (1.0 - F.DEPTH) * span
                stop = base_low - 0.1 * a[b]
                risk = level - stop
                if risk <= 0:
                    continue
                rp = risk / level * 100
                if not (F.MIN_RISK_PCT <= rp <= F.MAX_RISK_PCT):
                    continue
                tgt = level + F.RR * risk
                if k[i][4] <= level * 1.001:
                    continue
                if (k[i][4] - level) / level * 100 > F.MAX_DIST_PCT:
                    continue
                if k[i][4] >= tgt:
                    continue
                lvl = (level, stop, tgt, hi, base_low)
                break
            if not lvl:
                i += 1
                continue
            level, stop, tgt, hi, base_low = lvl
            arms += 1
            fill_at = None
            died = None
            for j in range(i + 1, min(i + 1 + FIB_WAIT_BARS, n)):
                if k[j][4] > hi:
                    died = "ran"
                    break
                if k[j][4] < base_low:
                    died = "broken"
                    break
                if k[j][3] <= level:
                    fill_at = j
                    break
            if fill_at is None:
                outcomes["expired" if died is None else died] += 1
                for j in range(i + 1, min(i + 1 + FIB_WAIT_BARS, n)):
                    if k[j][2] >= tgt:
                        miss_target += 1
                        break
                i += 1
                continue
            filled += 1
            risk = level - stop
            fee = (level * 2 * 0.0005) / risk
            out = None
            for j in range(fill_at, min(fill_at + 1 + FIB_TTL_BARS, n)):
                if k[j][3] <= stop:
                    out = -1.0
                    break
                if k[j][2] >= tgt:
                    out = F.RR
                    break
            if out is None:
                end = min(fill_at + FIB_TTL_BARS, n - 1)
                out = (k[end][4] - level) / risk
            r = out - fee
            rs.append(r)
            outcomes["win" if r > 0 else "loss"] += 1
            i = max(i + 1, fill_at + 1)

    print("FIB DIP, 180 DAYS, %d pairs" % len(files))
    print("levels armed : %d" % arms)
    print("filled       : %d  (%.1f%%)" % (filled, 100.0 * filled / max(arms, 1)))
    print("not filled   : %d  (%.1f%%)" % (arms - filled, 100.0 * (arms - filled) / max(arms, 1)))
    print("   ran away   : %d" % outcomes["ran"])
    print("   broke down : %d" % outcomes["broken"])
    print("   timed out  : %d" % outcomes["expired"])
    if rs:
        wins = [x for x in rs if x > 0]
        print("on the filled ones: %d win / %d loss, %.0f%% win, %+.0fR total, %+.2fR each" % (
            len(wins), len(rs) - len(wins), 100.0 * len(wins) / len(rs), sum(rs), sum(rs) / len(rs)))
    print("of the misses, the target was still reached: %d" % miss_target)


def main():
    ap = argparse.ArgumentParser(description="Track and score every signal")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--note", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--days", type=int, default=7)
    args = ap.parse_args()

    if args.dry_run:
        dry_run()
        return

    cfg = O.load_config(args.config)
    ledger = run_live(cfg)
    if args.note:
        token, chat = O.tg_token(), O.tg_chat()
        text = scoreboard(ledger, args.days)
        if token and chat:
            O.send_telegram(token, chat, text)
            print("sent")
        else:
            print("no TG_TOKEN / TG_CHAT_ID, nothing sent")


if __name__ == "__main__":
    main()
