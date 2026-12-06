#!/usr/bin/env python3
"""
Volume Momentum Scanner v2  (early entry, anti-chase)

Goal: catch the FIRST volume-backed push out of a range, not the 4th green candle.

Hard filters (these remove noise and late entries):
  - fresh volume spike (the candles just before were quiet)
  - at most MAX_PRIOR_GREENS green candles right before the signal candle
  - limited run-up before the signal candle, and 24h change not already huge
  - strong candle (closes near high, small upper wick) backed by aggressive buyers
  - not stretched above EMA20 / not overbought (RSI)
  - volume profile: price above POC, not far above the value-area high,
    no big high-volume node (resistance) just overhead
  - BTC not dumping
A 0-100 score then ranks what is left; only score >= MIN_SCORE is sent.

Every threshold can be overridden with an environment variable (see CONFIG).
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta


# ----------------------------- CONFIG -----------------------------
def _f(name, default):
    v = os.getenv(name)
    return float(v) if v not in (None, "") else float(default)


def _s(name, default):
    v = os.getenv(name)
    return v if v not in (None, "") else default


BASE = _s("BINANCE_BASE", "https://data-api.binance.vision")
INTERVAL = _s("INTERVAL", "15m")
INTERVAL_MIN = {"5m": 5, "15m": 15, "30m": 30, "1h": 60}.get(INTERVAL, 15)
TV_INTERVAL = {"5m": "5", "15m": "15", "30m": "30", "1h": "60"}.get(INTERVAL, "15")

TOP_N = int(_f("TOP_N", 180))
MIN_QUOTE_VOLUME = _f("MIN_QUOTE_VOLUME", 2_500_000)
MAX_24H_CHANGE = _f("MAX_24H_CHANGE", 20)       # % - skip coins that already ran today

PROFILE_N = int(1440 / INTERVAL_MIN)             # ~24h of candles for volume profile
CANDLES = max(150, PROFILE_N + 40)
VP_BINS = int(_f("VP_BINS", 40))

# volume
MIN_VOL_RATIO = _f("MIN_VOL_RATIO", 2.5)         # signal-candle volume vs 20-candle avg
MAX_PRIOR_VOL_RATIO = _f("MAX_PRIOR_VOL_RATIO", 2.0)  # previous 2 candles must be quieter
MIN_TAKER_BUY = _f("MIN_TAKER_BUY", 0.55)        # share of volume bought by aggressive buyers

# candle shape
MIN_CHANGE = _f("MIN_CHANGE", 1.2)               # % move of the signal candle
MAX_CHANGE = _f("MAX_CHANGE", 8.0)
MIN_CLOSE_POS = _f("MIN_CLOSE_POS", 0.65)        # close position inside candle range (1 = at high)
MAX_UPPER_WICK = _f("MAX_UPPER_WICK", 0.35)      # upper wick as share of range

# "already ran" filters
MAX_PRIOR_GREENS = int(_f("MAX_PRIOR_GREENS", 1))
MAX_PRIOR_RUNUP = _f("MAX_PRIOR_RUNUP", 4.0)     # % rise over 6 candles BEFORE the signal candle
MAX_EXT_EMA_ATR = _f("MAX_EXT_EMA_ATR", 3.5)     # distance above EMA20 in ATRs
MAX_RSI = _f("MAX_RSI", 70)                      # RSI before the signal candle

# volume profile
MAX_EXT_VAH_ATR = _f("MAX_EXT_VAH_ATR", 2.0)     # how far above value-area high we still accept
MAX_OVERHEAD = _f("MAX_OVERHEAD", 0.85)          # overhead high-volume node vs POC (1 = as heavy as POC)

# risk
MAX_RISK_PCT = _f("MAX_RISK_PCT", 4.0)
RR = _f("RR", 2.2)

# market filter
BTC_LOOKBACK = int(_f("BTC_LOOKBACK", max(1, 60 // INTERVAL_MIN)))  # ~1 hour
BTC_DROP_LIMIT = _f("BTC_DROP_LIMIT", 1.5)       # % BTC drop over lookback that pauses alerts

MIN_SCORE = _f("MIN_SCORE", 65)
COOLDOWN_HOURS = _f("COOLDOWN_HOURS", 4)
HEARTBEAT_HOURS = 2
DEBUG = _s("DEBUG", "1") == "1"                  # prints why coins were rejected in the Actions log

STATE_FILE = "state.json"
TG_TOKEN = os.getenv("TG_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "")

IST = timezone(timedelta(hours=5, minutes=30))

STABLES = {"USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD", "USDE", "EUR", "AEUR",
           "UST", "PAXG", "XUSD", "USD1"}


# ----------------------------- HTTP -----------------------------
def http_get(path, params=None, retries=3):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "volume-scanner/2.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            last = e
            time.sleep(1.4 * (attempt + 1))
    raise last


def get_symbols():
    """Top USDT pairs by 24h quote volume -> list of (symbol, 24h change %)."""
    data = http_get("/api/v3/ticker/24hr")
    out = []
    for t in data:
        s = t["symbol"]
        if not s.endswith("USDT"):
            continue
        base = s[:-4]
        if base in STABLES or base.endswith(("UP", "DOWN", "BULL", "BEAR")):
            continue
        qv = float(t["quoteVolume"])
        if qv < MIN_QUOTE_VOLUME:
            continue
        out.append((qv, s, float(t.get("priceChangePercent", 0) or 0)))
    out.sort(reverse=True)
    return [(s, chg) for _, s, chg in out[:TOP_N]]


# ----------------------------- INDICATORS -----------------------------
def ema(values, n):
    k = 2 / (n + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1 - k)
    return e


def rsi(closes, n=14):
    if len(closes) <= n:
        return 50.0
    diffs = [closes[j] - closes[j - 1] for j in range(1, len(closes))]
    ag = sum(max(d, 0) for d in diffs[:n]) / n
    al = sum(max(-d, 0) for d in diffs[:n]) / n
    for d in diffs[n:]:
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
    if al == 0:
        return 100.0
    return 100 - 100 / (1 + ag / al)


def atr(highs, lows, closes, n=14):
    trs = [max(highs[j] - lows[j],
               abs(highs[j] - closes[j - 1]),
               abs(lows[j] - closes[j - 1])) for j in range(1, len(closes))]
    if not trs:
        return 0.0
    return sum(trs[-n:]) / min(n, len(trs))


def volume_profile(highs, lows, vols, bins=VP_BINS):
    """Volume-at-price histogram. Each candle's volume is spread over the price bins it spans.
    Returns POC (most traded price), VAH/VAL (70% value area) and the raw histogram."""
    lo, hi = min(lows), max(highs)
    if hi <= lo:
        return None
    step = (hi - lo) / bins
    prof = [0.0] * bins
    for h, l, v in zip(highs, lows, vols):
        b0 = min(int((l - lo) / step), bins - 1)
        b1 = min(int((h - lo) / step), bins - 1)
        share = v / (b1 - b0 + 1)
        for b in range(b0, b1 + 1):
            prof[b] += share

    poc_i = max(range(bins), key=lambda b: prof[b])
    total = sum(prof)
    if total <= 0:
        return None
    acc, lo_i, hi_i = prof[poc_i], poc_i, poc_i
    while acc < total * 0.70 and (lo_i > 0 or hi_i < bins - 1):
        up = prof[hi_i + 1] if hi_i < bins - 1 else -1
        dn = prof[lo_i - 1] if lo_i > 0 else -1
        if up >= dn:
            hi_i += 1
            acc += prof[hi_i]
        else:
            lo_i -= 1
            acc += prof[lo_i]

    return {
        "lo": lo, "hi": hi, "step": step, "prof": prof, "peak": prof[poc_i],
        "poc": lo + (poc_i + 0.5) * step,
        "val": lo + lo_i * step,
        "vah": lo + (hi_i + 1) * step,
    }


# ----------------------------- SIGNAL LOGIC -----------------------------
def analyze(klines, chg24=0.0, now_ms=None):
    """Returns (signal_dict_or_None, reject_reason)."""
    now_ms = now_ms or int(time.time() * 1000)
    kl = [k for k in klines if k[6] < now_ms]          # closed candles only
    if len(kl) < PROFILE_N + 25:
        return None, "short_history"

    o = [float(k[1]) for k in kl]
    h = [float(k[2]) for k in kl]
    l = [float(k[3]) for k in kl]
    c = [float(k[4]) for k in kl]
    v = [float(k[5]) for k in kl]
    i = len(kl) - 1
    price = c[i]

    if chg24 > MAX_24H_CHANGE:
        return None, "24h_already_ran"

    # --- volume: must be a FRESH spike
    vol_avg = sum(v[i - 20:i]) / 20
    if vol_avg <= 0:
        return None, "no_volume"
    vr = v[i] / vol_avg
    if vr < MIN_VOL_RATIO:
        return None, "vol_low"
    if max(v[i - 1], v[i - 2]) / vol_avg >= MAX_PRIOR_VOL_RATIO:
        return None, "vol_not_fresh"

    # --- candle quality
    rng = h[i] - l[i]
    if rng <= 0 or c[i] <= o[i]:
        return None, "not_green"
    chg1 = (c[i] - c[i - 1]) / c[i - 1] * 100
    if chg1 < MIN_CHANGE:
        return None, "move_small"
    if chg1 > MAX_CHANGE:
        return None, "move_too_big"
    close_pos = (c[i] - l[i]) / rng
    upper_wick = (h[i] - max(o[i], c[i])) / rng
    if close_pos < MIN_CLOSE_POS:
        return None, "weak_close"
    if upper_wick > MAX_UPPER_WICK:
        return None, "upper_wick"

    # --- aggressive buyers (taker buy volume is field 9 of a Binance kline)
    tbr = float(kl[i][9]) / v[i] if v[i] > 0 else 0
    if tbr < MIN_TAKER_BUY:
        return None, "weak_buyers"

    # --- already running?
    greens = 0
    j = i - 1
    while j >= 0 and c[j] > o[j]:
        greens += 1
        j -= 1
    if greens > MAX_PRIOR_GREENS:
        return None, "already_running"

    pre_low = min(l[i - 6:i])
    prior_runup = (c[i - 1] - pre_low) / pre_low * 100
    if prior_runup > MAX_PRIOR_RUNUP:
        return None, "prior_runup"

    a = atr(h[:i], l[:i], c[:i])                      # volatility BEFORE the signal candle
    if a <= 0:
        return None, "no_atr"
    ema20 = ema(c[max(0, i - 80):i], 20)              # trend BEFORE the signal candle
    ext_ema = (c[i - 1] - ema20) / a                  # stretch BEFORE the signal candle
    if ext_ema > MAX_EXT_EMA_ATR:
        return None, "extended_ema"
    r = rsi(c[max(0, i - 100):i])                     # RSI BEFORE the signal candle
    if r > MAX_RSI:
        return None, "rsi_hot"

    # --- volume profile (built from the 24h BEFORE the signal candle)
    s = i - PROFILE_N
    vp = volume_profile(h[s:i], l[s:i], v[s:i])
    if not vp:
        return None, "no_profile"
    poc, vah, val = vp["poc"], vp["vah"], vp["val"]
    if price < poc:
        return None, "below_poc"
    ext_vah = (c[i - 1] - vah) / a                    # was it already far above value BEFORE the signal?
    if ext_vah > MAX_EXT_VAH_ATR:
        return None, "far_above_value"

    # high-volume node (resistance) within 2 ATR above price?
    if price >= vp["hi"]:
        overhead = 0.0                                # above the whole 24h range = blue sky
    else:
        b_lo = int((price - vp["lo"]) / vp["step"]) + 1
        b_hi = min(int((price + 2 * a - vp["lo"]) / vp["step"]), VP_BINS - 1)
        window = vp["prof"][b_lo:b_hi + 1] if b_lo <= b_hi else []
        overhead = (max(window) / vp["peak"]) if window else 0.0
    if overhead >= MAX_OVERHEAD:
        return None, "resistance_overhead"

    # --- risk
    swing_low = min(l[i - 3:i + 1])
    sl = min(swing_low - 0.15 * a, price - 0.8 * a)
    risk = price - sl
    risk_pct = risk / price * 100
    if risk_pct > MAX_RISK_PCT:
        return None, "risk_too_wide"
    tp = price + risk * RR

    # --- score
    fresh_break = c[i - 1] <= vah and price > vah
    tags = []
    score = min(25, max(0, (vr - 2.0) / 4.0 * 25))
    score += min(15, max(0, (tbr - 0.55) / 0.20 * 15))
    score += 15 if greens == 0 else (8 if greens == 1 else 3)
    if greens == 0:
        tags.append("1st green candle")
    if fresh_break:
        score += 20
        tags.append("VAH breakout")
    elif price > vah:
        score += 6
        tags.append("above value area")
    else:
        score += 10
        tags.append("inside value area")
    score += 10 * (1 - min(overhead, 1))
    if overhead < 0.3:
        tags.append("clear headroom")
    score += 10 if ext_ema <= 1 else (6 if ext_ema <= 2 else 2)
    score += 5 if close_pos >= 0.85 else 2

    if score < MIN_SCORE:
        return None, "score_low"

    return {
        "side": "BUY", "price": price, "sl": sl, "tp": tp,
        "risk_pct": risk_pct, "rr": RR,
        "vol_ratio": vr, "taker": tbr, "change_1": chg1,
        "poc": poc, "vah": vah, "val": val, "overhead": overhead,
        "rsi": r, "score": round(score), "tags": tags,
        "close_ms": kl[i][6],
    }, "ok"


def scan_symbol(item):
    sym, chg24 = item
    try:
        kl = http_get("/api/v3/klines", {"symbol": sym, "interval": INTERVAL, "limit": CANDLES})
        sig, reason = analyze(kl, chg24)
        if sig:
            sig["sym"] = sym
        return sig, reason
    except Exception as e:
        print(f"[warn] {sym}: {e}", file=sys.stderr)
        return None, "error"


def btc_state():
    """(change % over lookback, ok_to_alert)."""
    try:
        kl = http_get("/api/v3/klines", {"symbol": "BTCUSDT", "interval": INTERVAL, "limit": 30})
        now_ms = int(time.time() * 1000)
        c = [float(k[4]) for k in kl if k[6] < now_ms]
        chg = (c[-1] - c[-1 - BTC_LOOKBACK]) / c[-1 - BTC_LOOKBACK] * 100
        return chg, chg > -BTC_DROP_LIMIT
    except Exception as e:
        print(f"[warn] BTC filter: {e}", file=sys.stderr)
        return 0.0, True


# ----------------------------- STATE / TELEGRAM -----------------------------
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"last": {}, "last_heartbeat": 0}


def save_state(state):
    cutoff = int(time.time() * 1000) - 48 * 3600 * 1000     # drop stale cooldown entries
    state["last"] = {k: v for k, v in state.get("last", {}).items() if v.get("ts", 0) > cutoff}
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def send_telegram(text, buttons=None):
    if not (TG_TOKEN and TG_CHAT_ID):
        print("[dry-run]\n" + text)
        return True

    payload = {
        "chat_id": TG_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if buttons:
        payload["reply_markup"] = json.dumps({"inline_keyboard": buttons})

    data = urllib.parse.urlencode(payload).encode()
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    try:
        urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=20).read()
        return True
    except Exception as e:
        print(f"[warn] Telegram: {e}", file=sys.stderr)
        return False


def fmt(p):
    if p >= 100:
        return f"{p:,.2f}"
    if p >= 1:
        return f"{p:.4f}".rstrip("0").rstrip(".")
    return f"{p:.6f}".rstrip("0").rstrip(".")


# ----------------------------- MAIN -----------------------------
def main():
    state = load_state()
    last = state.setdefault("last", {})
    now_ms = int(time.time() * 1000)
    cooldown_ms = COOLDOWN_HOURS * 3600 * 1000
    now_ist = datetime.now(IST).strftime("%d %b %I:%M %p IST")

    symbols = get_symbols()
    btc_chg, btc_ok = btc_state()
    print(f"Full scan: {len(symbols)} pairs | {INTERVAL} | BTC {btc_chg:+.2f}% "
          f"({'ok' if btc_ok else 'PAUSED'})")

    with ThreadPoolExecutor(max_workers=10) as ex:
        scanned = list(ex.map(scan_symbol, symbols))

    if DEBUG:
        reasons = Counter(reason for _, reason in scanned)
        print("Filter summary:", dict(reasons.most_common()))

    results = [sig for sig, _ in scanned if sig]
    fresh = [r for r in results
             if now_ms - last.get(r["sym"], {}).get("ts", 0) >= cooldown_ms]

    if not btc_ok and fresh:
        print(f"BTC dropped {btc_chg:.2f}% - suppressing {len(fresh)} signal(s)")
        fresh = []

    # heartbeat every 2 hours
    if now_ms - state.get("last_heartbeat", 0) > HEARTBEAT_HOURS * 3600 * 1000:
        btc_txt = f"BTC {btc_chg:+.1f}%" + ("" if btc_ok else " (alerts paused)")
        send_telegram(f"Volume Scanner alive | {now_ist} | {btc_txt} | New signals: {len(fresh)}")
        state["last_heartbeat"] = now_ms

    for r in sorted(fresh, key=lambda x: x["score"], reverse=True):
        sym = r["sym"]
        sl_pct = (r["price"] - r["sl"]) / r["price"] * 100
        tp_pct = (r["tp"] - r["price"]) / r["price"] * 100
        chart_link = f"https://www.tradingview.com/chart/?symbol=BINANCE:{sym}&interval={TV_INTERVAL}"
        binance_link = f"https://www.binance.com/en/trade/{sym}"

        text = (
            f"<b>EARLY BUY</b>  {sym[:-4]}/USDT   Score <b>{r['score']}</b>\n\n"
            f"Entry: <b>{fmt(r['price'])}</b>\n"
            f"Stop Loss: {fmt(r['sl'])} (-{sl_pct:.1f}%)\n"
            f"Take Profit: {fmt(r['tp'])} (+{tp_pct:.1f}%)  R:R 1:{r['rr']:.1f}\n\n"
            f"Volume: {r['vol_ratio']:.1f}x | Buyers: {r['taker'] * 100:.0f}%\n"
            f"Move: {r['change_1']:.1f}% | RSI {r['rsi']:.0f}\n"
            f"POC {fmt(r['poc'])} | VAH {fmt(r['vah'])}\n"
            f"Setup: {', '.join(r['tags'])}\n"
            f"Time: {now_ist}"
        )
        buttons = [[
            {"text": "View Chart", "url": chart_link},
            {"text": "Binance", "url": binance_link},
        ]]

        send_telegram(text, buttons)
        last[sym] = {"ts": now_ms}
        time.sleep(0.3)

    save_state(state)


if __name__ == "__main__":
    main()
