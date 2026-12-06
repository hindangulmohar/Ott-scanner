#!/usr/bin/env python3
"""
Backtest for the Volume Momentum Scanner: v2 (ott_scanner.py) vs the old v1 logic.

Run it in the same folder as ott_scanner.py:
    python backtest.py

Settings (environment variables):
    DAYS=21          how many days back to test
    HOLD_HOURS=8     a trade that hits neither SL nor TP is closed after this long
    FEE_PCT=0.2      round-trip fee in % (0.1% per side on Binance spot)
    BT_TOP_N=120     how many top-volume coins to test
    MIN_SCORE=65     score gate for the headline v2 result (a sweep of other gates is also printed)
    BASELINE=1       also run the old v1 logic (30m candles) for comparison
    REFRESH=0        1 = ignore the local data cache and download again
Any scanner threshold works too (MAX_PRIOR_GREENS=0, MIN_VOL_RATIO=3 ...), same names as the scanner,
so you can test a change before putting it in the live YML.

How a trade is judged: enter at the close of the signal candle, then walk forward candle by candle.
If a candle touches both SL and TP, it counts as a loss (worst case). If neither is hit within
HOLD_HOURS, the trade is closed at that candle's close ("timeout"). R = profit in units of risk
(win = +R:R, loss = -1, fees subtracted).

Known limits: coins are picked by TODAY'S volume ranking (hindsight bias, tends to flatter results),
no slippage, and no limit on how many trades are open at once.
"""

import csv
import os
import pickle
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

REPORT_MIN_SCORE = float(os.getenv("MIN_SCORE") or 65)
os.environ["MIN_SCORE"] = "0"          # the score gate is applied afterwards so it can be swept

import ott_scanner as sc               # noqa: E402

DAYS = int(os.getenv("DAYS") or 21)
HOLD_HOURS = float(os.getenv("HOLD_HOURS") or 8)
FEE_PCT = float(os.getenv("FEE_PCT") or 0.2)
BT_TOP_N = int(os.getenv("BT_TOP_N") or sc.TOP_N)
BASELINE = (os.getenv("BASELINE") or "1") == "1"
REFRESH = (os.getenv("REFRESH") or "0") == "1"
SWEEP = [0, 55, 60, 65, 70, 75, 80, 85]

V1_INTERVAL = "30m"
V1_MIN = 30


# ----------------------------- data -----------------------------
def fetch_klines(sym, interval, start_ms):
    out, start = [], start_ms
    while True:
        kl = sc.http_get("/api/v3/klines",
                         {"symbol": sym, "interval": interval, "startTime": start, "limit": 1000})
        if not kl:
            break
        out.extend(kl)
        if len(kl) < 1000:
            break
        start = kl[-1][0] + 1
    now = int(time.time() * 1000)
    return [k for k in out if k[6] < now]


def fetch_many(symbols, interval, start_ms):
    def one(s):
        try:
            return s, fetch_klines(s, interval, start_ms)
        except Exception as e:
            print(f"[warn] {s} {interval}: {e}", file=sys.stderr)
            return s, []
    with ThreadPoolExecutor(max_workers=8) as ex:
        return {s: kl for s, kl in ex.map(one, symbols) if kl}


# ----------------------------- simulation -----------------------------
def simulate(kl, i, entry, sl, tp, hold, rr):
    risk = entry - sl
    if risk <= 0:
        return None
    fee_r = (FEE_PCT / 100 * entry) / risk
    end = min(i + hold, len(kl) - 1)
    hi_max, lo_min = entry, entry
    for j in range(i + 1, end + 1):
        hi, lo = float(kl[j][2]), float(kl[j][3])
        hi_max, lo_min = max(hi_max, hi), min(lo_min, lo)
        if lo <= sl:                                   # stop checked first = conservative
            return _res("loss", -1 - fee_r, j - i, entry, hi_max, lo_min)
        if hi >= tp:
            return _res("win", rr - fee_r, j - i, entry, hi_max, lo_min)
    if end - i < hold:                                 # not enough future data to judge yet
        return None
    exit_px = float(kl[end][4])
    return _res("timeout", (exit_px - entry) / risk - fee_r, end - i, entry, hi_max, lo_min)


def _res(outcome, r, bars, entry, hi_max, lo_min):
    return {"outcome": outcome, "r": r, "bars": bars,
            "mfe": (hi_max / entry - 1) * 100, "mae": (lo_min / entry - 1) * 100}


def v1_signal(kl):
    """The previous scanner logic (30m), unchanged."""
    if len(kl) < 30:
        return None
    closes = [float(k[4]) for k in kl]
    volumes = [float(k[5]) for k in kl]
    lows = [float(k[3]) for k in kl]
    i = len(closes) - 1
    vol_avg = sum(volumes[i - 20:i]) / 20
    if vol_avg <= 0 or volumes[i] / vol_avg < 2.8:
        return None
    change_1 = (closes[i] - closes[i - 1]) / closes[i - 1] * 100
    change_3 = (closes[i] - closes[i - 3]) / closes[i - 3] * 100
    if (change_1 < 1.8 and change_3 < 3.5) or change_1 > 12:
        return None
    price = closes[i]
    sl = price - (price - min(lows[i - 8:i + 1])) * 0.7
    risk = price - sl
    if risk <= 0:
        return None
    return {"price": price, "sl": sl, "tp": price + risk * 2.2, "rr": 2.2}


def run_v1(sym, kl, eval_start):
    hold = int(HOLD_HOURS * 60 / V1_MIN)
    out = []
    for i in range(len(kl)):
        if kl[i][0] < eval_start or i < 30:
            continue
        sig = v1_signal(kl[max(0, i - 99):i + 1])
        if not sig:
            continue
        res = simulate(kl, i, sig["price"], sig["sl"], sig["tp"], hold, sig["rr"])
        if res:
            res.update(sym=sym, ts=kl[i][6], score=100, entry=sig["price"], sl=sig["sl"],
                       tp=sig["tp"], btc_chg=0.0, vol_ratio=0, tags="")
            out.append(res)
    return out


def run_v2(sym, kl, btc_idx, btc_close, eval_start, reasons):
    hold = int(HOLD_HOURS * 60 / sc.INTERVAL_MIN)
    closes = [float(k[4]) for k in kl]
    out = []
    for i in range(len(kl)):
        if kl[i][0] < eval_start or i < sc.PROFILE_N + 25:
            continue
        chg24 = (closes[i] / closes[i - sc.PROFILE_N] - 1) * 100
        window = kl[max(0, i - sc.CANDLES + 1):i + 1]
        sig, why = sc.analyze(window, chg24, now_ms=kl[i][6] + 1)
        reasons[why] += 1
        if not sig:
            continue
        res = simulate(kl, i, sig["price"], sig["sl"], sig["tp"], hold, sig["rr"])
        if not res:
            continue
        b = btc_idx.get(kl[i][0])
        btc_chg = 0.0
        if b is not None and b >= sc.BTC_LOOKBACK:
            prev = btc_close[b - sc.BTC_LOOKBACK]
            btc_chg = (btc_close[b] / prev - 1) * 100
        res.update(sym=sym, ts=kl[i][6], score=sig["score"], entry=sig["price"], sl=sig["sl"],
                   tp=sig["tp"], btc_chg=btc_chg, vol_ratio=sig["vol_ratio"],
                   tags=", ".join(sig["tags"]))
        out.append(res)
    return out


# ----------------------------- reporting -----------------------------
def apply_rules(trades, min_score, btc_filter=True):
    """Same rules as live: score gate, BTC pause, per-coin cooldown."""
    out, last = [], {}
    cd = sc.COOLDOWN_HOURS * 3600 * 1000
    for t in sorted(trades, key=lambda x: x["ts"]):
        if t["score"] < min_score:
            continue
        if btc_filter and t["btc_chg"] <= -sc.BTC_DROP_LIMIT:
            continue
        if t["ts"] - last.get(t["sym"], -10 ** 18) < cd:
            continue
        last[t["sym"]] = t["ts"]
        out.append(t)
    return out


def stats(tr):
    n = len(tr)
    if n == 0:
        return None
    w = sum(t["outcome"] == "win" for t in tr)
    l = sum(t["outcome"] == "loss" for t in tr)
    rs = [t["r"] for t in tr]
    gp = sum(r for r in rs if r > 0)
    gl = -sum(r for r in rs if r < 0)
    return {"n": n, "win": w / n * 100, "loss": l / n * 100, "to": (n - w - l) / n * 100,
            "avg_r": sum(rs) / n, "tot_r": sum(rs), "pf": (gp / gl) if gl > 0 else float("inf"),
            "mae": sum(t["mae"] for t in tr) / n, "mfe": sum(t["mfe"] for t in tr) / n}


HEAD = f"{'':<22}{'trades':>7}{'win%':>7}{'loss%':>7}{'t/o%':>7}{'avgR':>8}{'PF':>6}{'totR':>8}"


def row(label, s):
    if not s:
        return f"{label:<22}{'0':>7}"
    pf = f"{s['pf']:.2f}" if s["pf"] != float("inf") else "inf"
    return (f"{label:<22}{s['n']:>7}{s['win']:>7.1f}{s['loss']:>7.1f}{s['to']:>7.1f}"
            f"{s['avg_r']:>8.2f}{pf:>6}{s['tot_r']:>8.1f}")


def ist(ts):
    return datetime.fromtimestamp(ts / 1000, sc.IST)


# ----------------------------- main -----------------------------
def main():
    now = int(time.time() * 1000)
    eval_start = now - DAYS * 86400 * 1000
    start2 = eval_start - (sc.PROFILE_N + 40) * sc.INTERVAL_MIN * 60000
    start1 = eval_start - 120 * V1_MIN * 60000
    cache = f"bt_cache_{sc.INTERVAL}_{DAYS}_{BT_TOP_N}.pkl"

    data = None
    if not REFRESH and os.path.exists(cache) and time.time() - os.path.getmtime(cache) < 12 * 3600:
        with open(cache, "rb") as f:
            data = pickle.load(f)
        print(f"Using cached data ({cache})")

    if data is None:
        try:
            symbols = [s for s, _ in sc.get_symbols()][:BT_TOP_N]
        except Exception as e:
            print(f"Could not reach Binance: {e}")
            sys.exit(1)
        print(f"Downloading {len(symbols)} coins x {DAYS} days ({sc.INTERVAL})...")
        v2 = fetch_many(symbols, sc.INTERVAL, start2)
        btc = fetch_many(["BTCUSDT"], sc.INTERVAL, start2).get("BTCUSDT", [])
        v1 = {}
        if BASELINE:
            print("Downloading 30m data for the old-logic baseline...")
            v1 = fetch_many(symbols, V1_INTERVAL, start1)
        data = {"v2": v2, "v1": v1, "btc": btc}
        with open(cache, "wb") as f:
            pickle.dump(data, f)

    v2, v1, btc = data["v2"], data["v1"], data["btc"]
    if not v2:
        print("No candle data downloaded.")
        sys.exit(1)

    btc_idx = {k[0]: j for j, k in enumerate(btc)}
    btc_close = [float(k[4]) for k in btc]

    print(f"Replaying {len(v2)} coins...")
    reasons = Counter()
    t2 = []
    for sym, kl in v2.items():
        t2.extend(run_v2(sym, kl, btc_idx, btc_close, eval_start, reasons))
    t1 = []
    for sym, kl in v1.items():
        t1.extend(run_v1(sym, kl, eval_start))

    head = apply_rules(t2, REPORT_MIN_SCORE)
    first = min((t["ts"] for t in t2), default=now)

    out = []
    p = out.append
    p("=" * 78)
    p(f"BACKTEST  last {DAYS} days | {len(v2)} coins | {sc.INTERVAL} candles | "
      f"hold {HOLD_HOURS:g}h | fees {FEE_PCT}%")
    p("=" * 78)
    p("")
    p(HEAD)
    if BASELINE:
        p(row("OLD logic (30m)", stats(apply_rules(t1, 0, btc_filter=False))))
    p(row(f"NEW v2 (score>={REPORT_MIN_SCORE:g})", stats(head)))
    p("")
    p("NEW v2 by minimum score (BTC filter + cooldown applied):")
    p(HEAD)
    for th in SWEEP:
        p(row(f"score >= {th}", stats(apply_rules(t2, th))))
    p("")

    p("Headline v2 trades per week:")
    wk = defaultdict(list)
    for t in head:
        wk[ist(t["ts"]).strftime("%G-W%V")].append(t)
    p(HEAD)
    for k in sorted(wk):
        p(row(k, stats(wk[k])))
    p("")

    s = stats(head)
    if s:
        p(f"Headline v2: avg worst dip after entry {s['mae']:.2f}% | avg best run {s['mfe']:.2f}% | "
          f"{s['n'] / max(DAYS, 1):.1f} signals/day")
        p("(PF = gross profit / gross loss; PF above 1 and avgR above 0 means it made money after fees)")
    p("")
    p("Why candles were rejected (v2, all coin-candles tested):")
    tot = sum(reasons.values())
    for why, c in reasons.most_common(12):
        p(f"  {why:<22}{c:>9}  {c / tot * 100:5.1f}%")
    p("")
    p("Caveats: coins are today's top-volume list (hindsight bias), no slippage, positions overlap.")
    p("A few weeks is a small sample - judge by avgR and PF across the weeks, not one win rate.")
    print("\n".join(out))

    with open("backtest_trades.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time_ist", "symbol", "score", "entry", "sl", "tp", "outcome", "r",
                    "bars", "mfe_pct", "mae_pct", "vol_ratio", "btc_chg", "tags"])
        for t in head:
            w.writerow([ist(t["ts"]).strftime("%Y-%m-%d %H:%M"), t["sym"], t["score"],
                        t["entry"], t["sl"], t["tp"], t["outcome"], round(t["r"], 3), t["bars"],
                        round(t["mfe"], 2), round(t["mae"], 2), round(t["vol_ratio"], 2),
                        round(t["btc_chg"], 2), t["tags"]])
    print("\nTrade list saved to backtest_trades.csv")


if __name__ == "__main__":
    main()
