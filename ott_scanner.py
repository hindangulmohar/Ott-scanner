#!/usr/bin/env python3
"""
OTT (Optimized Trend Tracker) scanner for crypto.

Follows the TradingView script "Optimized Trend Tracker" (KivancOzbilgic), default inputs:
source = close, OTT Period 2, OTT Percent 1.4, moving average type VAR.
Signals are the script's default Buy / Sell labels ("Support Line Crossing Signals"):
    BUY  = crossover(MAvg, OTT[2])        SELL = crossunder(MAvg, OTT[2])
Scans the most-traded Binance USDT pairs and sends a Telegram message when a signal is CONFIRMED
on a closed candle. Optional EARLY alerts (candle still forming) are off by default.

Only stdlib is used, so nothing needs to be installed.
"""
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

# data-api.binance.vision = Binance public market-data mirror (not geo-blocked on cloud servers)
BASE = os.getenv("BINANCE_BASE", "https://data-api.binance.vision")
INTERVAL = os.getenv("INTERVAL", "1h")
TOP_N = int(os.getenv("TOP_N", "300"))                    # how many pairs to scan (by 24h volume)
MIN_QUOTE_VOLUME = float(os.getenv("MIN_QUOTE_VOLUME", "1000000"))  # skip illiquid pairs (USDT)
OTT_PERIOD = int(os.getenv("OTT_PERIOD", "2"))
OTT_PERCENT = float(os.getenv("OTT_PERCENT", "1.4"))
CANDLES = int(os.getenv("CANDLES", "1000"))               # history for the indicator to settle (Binance max 1000)
TG_TOKEN = os.getenv("TG_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "")
# Where the coin name in an alert links to (TradingView, so it can open in the TradingView iPhone app).
# Placeholders: {COIN}=BTC, {SYM}=BTCUSDT, {TF}=chart interval code (60 = 1 hour).
LINK_TEMPLATE = os.getenv("LINK_TEMPLATE", "https://www.tradingview.com/chart/?symbol=BINANCE:{SYM}&interval={TF}")
# A second small "alt" link next to each coin, using TradingView's symbol-page format, so you can
# test which style opens your app. Set ALT_LINK_TEMPLATE to an empty value to hide it.
ALT_LINK_TEMPLATE = os.getenv("ALT_LINK_TEMPLATE", "https://www.tradingview.com/symbols/{SYM}/?exchange=BINANCE")
STATE_FILE = os.getenv("STATE_FILE", "state.json")        # remembers what was already alerted
MAX_AGE_MIN = int(os.getenv("MAX_AGE_MIN", "50"))         # ignore signals from candles closed longer ago than this
# EARLY alerts: also check the candle that is still forming, like TradingView's live chart does.
# They arrive sooner but can reverse before the candle closes (fake breakouts). OFF by default:
# only signals confirmed on a CLOSED candle are sent. Set EARLY_ALERTS=1 to turn them on.
EARLY_ALERTS = os.getenv("EARLY_ALERTS", "0") == "1"
# Coins to skip, comma separated. These Binance pairs behave like tokenized stocks/ETFs (names ending
# in B, share-like prices), not cryptocurrencies. Add or remove names in scan.yml (EXCLUDE_COINS).
EXCLUDE = {c.strip().upper() for c in os.getenv(
    "EXCLUDE_COINS", "MUB,SNDKB,ANTB,CRCLB,SPCXB,MSTRB,SKHYB,SOXSB,KORUB,SNXXB").split(",") if c.strip()}
VOLUME = {}   # 24h USDT volume per pair, filled by get_symbols()

STABLES = {"USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD", "USDE", "EUR", "AEUR", "UST", "PAXG", "XUSD", "USD1"}


def http_get(path, params=None, retries=3):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "ott-scanner/1.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except Exception as e:  # noqa
            last = e
            time.sleep(1.5 * (attempt + 1))
    raise last


def compute_ott(closes, period=OTT_PERIOD, percent=OTT_PERCENT):
    """Port of KivancOzbilgic's OTT Pine script (MAtype = VAR). Returns (mavg, ott)."""
    n = len(closes)
    valpha = 2.0 / (period + 1)
    vud = [0.0] * n
    vdd = [0.0] * n
    for i in range(1, n):
        d = closes[i] - closes[i - 1]
        vud[i] = d if d > 0 else 0.0
        vdd[i] = -d if d < 0 else 0.0

    mavg = [0.0] * n
    for i in range(n):
        if i >= 8:  # sum over last 9 bars, like math.sum(x, 9)
            ud = sum(vud[i - 8:i + 1])
            dd = sum(vdd[i - 8:i + 1])
            cmo = (ud - dd) / (ud + dd) if (ud + dd) != 0 else 0.0
        else:
            cmo = 0.0
        a = valpha * abs(cmo)
        prev = mavg[i - 1] if i > 0 else 0.0
        mavg[i] = a * closes[i] + (1 - a) * prev

    long_stop = [0.0] * n
    short_stop = [0.0] * n
    direction = [1] * n
    ott = [0.0] * n
    for i in range(n):
        fark = mavg[i] * percent * 0.01
        ls = mavg[i] - fark
        ss = mavg[i] + fark
        if i > 0:
            ls_prev = long_stop[i - 1]
            ss_prev = short_stop[i - 1]
            if mavg[i] > ls_prev:
                ls = max(ls, ls_prev)
            if mavg[i] < ss_prev:
                ss = min(ss, ss_prev)
            d = direction[i - 1]
            if d == -1 and mavg[i] > ss_prev:
                d = 1
            elif d == 1 and mavg[i] < ls_prev:
                d = -1
            direction[i] = d
        long_stop[i] = ls
        short_stop[i] = ss
        mt = ls if direction[i] == 1 else ss
        if mavg[i] > mt:
            ott[i] = mt * (200 + percent) / 200
        else:
            ott[i] = mt * (200 - percent) / 200
    return mavg, ott


def recent_signal(closes, lookback=1):
    """Newest BUY/SELL cross among the last `lookback` candles in `closes`.
    Returns (signal, bars_back); bars_back=0 means the very last candle.
    Pine: crossover(MAvg, OTT[2]) / crossunder(MAvg, OTT[2])."""
    if len(closes) < 60:
        return None, None
    mavg, ott = compute_ott(closes)
    n = len(closes)
    for back in range(lookback):
        i = n - 1 - back
        o_now, o_prev = ott[i - 2], ott[i - 3]
        if mavg[i] > o_now and mavg[i - 1] <= o_prev:
            return "BUY", back
        if mavg[i] < o_now and mavg[i - 1] >= o_prev:
            return "SELL", back
    return None, None


def last_signal(closes):
    """Signal on the last candle in `closes`: 'BUY', 'SELL' or None."""
    return recent_signal(closes, 1)[0]


def interval_minutes(iv):
    n = int(re.sub(r"\D", "", iv) or 60)
    return n * {"m": 1, "h": 60, "d": 1440}.get(iv[-1], 60)


# How many of the most recent closed candles to check for a fresh cross. On 15m this is 2, so a
# delayed GitHub run still catches the previous candle's flip instead of missing it.
RECENT_BARS = max(1, -(-MAX_AGE_MIN // interval_minutes(INTERVAL)))


def get_symbols():
    data = http_get("/api/v3/ticker/24hr")
    out = []
    for t in data:
        s = t["symbol"]
        if not s.endswith("USDT"):
            continue
        base = s[:-4]
        if base in STABLES or base in EXCLUDE or base.endswith(("UP", "DOWN", "BULL", "BEAR")):
            continue
        qv = float(t["quoteVolume"])
        if qv < MIN_QUOTE_VOLUME:
            continue
        VOLUME[s] = qv
        out.append((qv, s))
    out.sort(reverse=True)
    return [s for _, s in out[:TOP_N]]


def scan_symbol(sym):
    try:
        kl = http_get("/api/v3/klines", {"symbol": sym, "interval": INTERVAL, "limit": CANDLES})
        now_ms = int(time.time() * 1000)
        closed = [k for k in kl if k[6] < now_ms]  # candles that have finished
        out = []
        sig, back = recent_signal([float(k[4]) for k in closed], RECENT_BARS)
        if sig:
            out.append((sym, sig, float(closed[-1][4]), closed[-1 - back][6], "CONFIRMED"))
        if EARLY_ALERTS and len(kl) > len(closed):  # the last candle is still forming
            live = [float(k[4]) for k in kl]
            sig = last_signal(live)
            if sig:
                out.append((sym, sig, live[-1], kl[-1][0], "EARLY"))
        return out
    except Exception as e:  # noqa
        print(f"[warn] {sym}: {e}", file=sys.stderr)
    return None


def fmt_price(p):
    return f"{p:,.2f}" if p >= 1 else f"{p:.6f}".rstrip("0")


def fmt_vol(v):
    if v >= 1e9:
        return f"${v / 1e9:.2f}B"
    if v >= 1e6:
        return f"${v / 1e6:.1f}M"
    return f"${v / 1e3:.0f}K"


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:  # noqa
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def send_telegram(text):
    """Sends an HTML-formatted message (so the coin name can be a tappable link)."""
    if not (TG_TOKEN and TG_CHAT_ID):
        print("[dry-run] Telegram not configured. Message would be:\n" + text)
        return True
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    body = urllib.parse.urlencode({
        "chat_id": TG_CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true",
    }).encode()
    for attempt in range(4):
        try:
            urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=20).read()
            return True
        except urllib.error.HTTPError as e:
            if e.code == 429:  # Telegram asks us to slow down: wait as long as it says, then retry
                try:
                    wait = json.loads(e.read().decode()).get("parameters", {}).get("retry_after", 3)
                except Exception:  # noqa
                    wait = 3
                time.sleep(min(int(wait), 30) + 1)
                continue
            print(f"[warn] Telegram rejected a message (HTTP {e.code})", file=sys.stderr)
            return False
        except Exception as e:  # noqa
            print(f"[warn] Telegram send failed: {e}", file=sys.stderr)
            time.sleep(2)
    return False


def send_in_chunks(lines, limit=3800):
    """Sends lines in several messages if too long (Telegram limit is 4096 characters).
    Splits only BETWEEN lines so an HTML link is never cut in half."""
    cur = ""
    for ln in lines:
        if cur and len(cur) + len(ln) + 1 > limit:
            send_telegram(cur.strip("\n"))
            cur = ln
        else:
            cur = f"{cur}\n{ln}" if cur else ln
    if cur.strip():
        send_telegram(cur.strip("\n"))


TF_TV = {"15m": "15", "30m": "30", "1h": "60", "2h": "120", "4h": "240", "1d": "D"}
IST = timezone(timedelta(hours=5, minutes=30))


def _fill(template, base, tf_code):
    return (template.replace("{COIN}", base.upper()).replace("{SYM}", base.upper() + "USDT")
            .replace("{TF}", tf_code))


def coin_link(base, label, tf_code="60"):
    """Coin name as a tappable TradingView link."""
    url = _fill(LINK_TEMPLATE, base, tf_code)
    return f'<a href="{html.escape(url, quote=True)}">{html.escape(label)}</a>'


def alt_link(base, tf_code="60"):
    """Small extra link to the symbol page (for testing which link style opens your app)."""
    if not ALT_LINK_TEMPLATE.strip():
        return ""
    url = _fill(ALT_LINK_TEMPLATE, base, tf_code)
    return f'  (<a href="{html.escape(url, quote=True)}">alt</a>)'


def analyze(closes):
    """Returns (side_now, last_signal, candles_ago, index_of_last_signal)."""
    n = len(closes)
    mavg, ott = compute_ott(closes)
    side = "BUY" if mavg[n - 1] > ott[n - 3] else "SELL"
    for k in range(n - 1, 2, -1):
        if mavg[k] > ott[k - 2] and mavg[k - 1] <= ott[k - 3]:
            return side, "BUY", n - 1 - k, k
        if mavg[k] < ott[k - 2] and mavg[k - 1] >= ott[k - 3]:
            return side, "SELL", n - 1 - k, k
    return side, None, None, None


def manual_scan(text):
    """On-demand mode: SCAN_COINS="BTC ETH 4h" -> check those coins and reply on Telegram."""
    tf = INTERVAL if INTERVAL in TF_TV else "1h"   # default timeframe = the scanner's timeframe
    coins = []
    for tok in re.split(r"[\s,]+", text.strip()):
        if tok.lower() in TF_TV:
            tf = tok.lower()
        elif tok:
            coins.append(tok)
    blocks = []
    for raw in coins[:8]:
        sym = re.sub(r"[^A-Z0-9]", "", raw.upper())
        if not sym:
            continue
        if not sym.endswith("USDT"):
            sym += "USDT"
        base = sym[:-4]
        try:
            kl = http_get("/api/v3/klines", {"symbol": sym, "interval": tf, "limit": CANDLES}, retries=1)
        except Exception:  # noqa
            blocks.append(f"Couldn't find {base}/USDT on Binance.")
            continue
        now_ms = int(time.time() * 1000)
        kl = [k for k in kl if k[6] < now_ms]
        if len(kl) < 60:
            blocks.append(f"Not enough history for {base}/USDT.")
            continue
        closes = [float(k[4]) for k in kl]
        side, sig, ago, idx = analyze(closes)
        icon = "🟢" if side == "BUY" else "🔴"
        lines = [f"{icon} {coin_link(base, base + '/USDT', TF_TV[tf])} · {tf.upper()}{alt_link(base, TF_TV[tf])}",
                 f"Side now: {side} (price-average {'above' if side == 'BUY' else 'below'} OTT)"]
        if sig:
            when = datetime.fromtimestamp((kl[idx][6] + 1) / 1000, IST).strftime("%d %b, %I:%M %p") + " IST"
            if ago == 0:
                lines.append(f"🔔 New {sig} signal on the latest closed candle ({when})")
            else:
                lines.append(f"Last signal: {sig}, {ago} candle{'s' if ago != 1 else ''} ago ({when})")
        else:
            lines.append("No recent crossover found in the loaded history.")
        lines.append(f"Last close: {fmt_price(closes[-1])}")
        blocks.append("\n".join(lines))
    if not blocks:
        blocks.append("No coins given. Example: BTC ETH 4h")
    flat = []
    for b in blocks:
        flat += b.split("\n") + [""]
    send_in_chunks(flat)


def main():
    manual = os.getenv("SCAN_COINS", "").strip()
    if manual:
        manual_scan(manual)
        return
    symbols = get_symbols()
    print(f"Scanning {len(symbols)} pairs on {INTERVAL}...")
    with ThreadPoolExecutor(max_workers=12) as ex:
        results = [r for rs in ex.map(scan_symbol, symbols) if rs for r in rs]
    now_ms = int(time.time() * 1000)
    state = load_state()
    fresh = {"EARLY": [], "CONFIRMED": []}
    for sym, sig, price, ref_ms, kind in results:
        if kind == "CONFIRMED" and now_ms - ref_ms > MAX_AGE_MIN * 60 * 1000:
            continue  # too old (e.g. after a long GitHub delay or lost state)
        skey = sym if kind == "CONFIRMED" else "E:" + sym
        if state.get(skey) == f"{sig}:{ref_ms}":
            continue  # already alerted on a previous run
        fresh[kind].append((sym, sig, price, ref_ms, skey))
    print(f"Signals found: {len(results)}  |  new EARLY: {len(fresh['EARLY'])}, "
          f"new CONFIRMED: {len(fresh['CONFIRMED'])}")
    if not fresh["EARLY"] and not fresh["CONFIRMED"]:
        save_state(state)
        return

    tf_code = TF_TV.get(INTERVAL, "60")

    def alert_text(sym, sig, price, ref_ms, kind):
        """One message for ONE coin."""
        base = sym[:-4]
        icon = "🟢" if sig == "BUY" else "🔴"
        head = f"{icon} {sig} · {coin_link(base, base + '/USDT', tf_code)} · {INTERVAL}"
        if kind == "EARLY":
            head = "⚡ EARLY " + head
        info = f"Price {fmt_price(price)}"
        if sym in VOLUME:
            info += f" · 24h vol {fmt_vol(VOLUME[sym])}"
        if kind == "CONFIRMED":  # candle close time of this signal (IST) and how long ago that was
            age = max(0, (now_ms - (ref_ms + 1)) // 60000)
            age_txt = f"{age}m ago" if age < 60 else f"{age // 60}h{age % 60:02d}m ago"
            when = f"Candle closed {datetime.fromtimestamp((ref_ms + 1) / 1000, IST).strftime('%H:%M')} IST ({age_txt})"
        else:
            when = "Candle still open, not confirmed yet"
        return f"{head}\n{info}\n{when}{alt_link(base, tf_code)}"

    # newest signals first, and bigger (more liquid) coins before smaller ones
    todo = [(kind, r) for kind in ("EARLY", "CONFIRMED") for r in fresh[kind]]
    todo.sort(key=lambda kr: (-kr[1][3], -VOLUME.get(kr[1][0], 0)))
    failed = 0
    for kind, (sym, sig, price, ref_ms, skey) in todo:
        if send_telegram(alert_text(sym, sig, price, ref_ms, kind)):
            state[skey] = f"{sig}:{ref_ms}"   # remember only alerts that were really delivered
            save_state(state)
        else:
            failed += 1
        time.sleep(0.4)                         # stay under Telegram's rate limit
    print(f"Sent {len(todo) - failed} alert(s), {failed} failed")
    if failed:
        sys.exit(1)  # makes the run show a red X so you notice


if __name__ == "__main__":
    main()
