#!/usr/bin/env python3
"""One-off: add the loss-aware mute to ott_scanner.py.

Every replacement must match exactly once, so a changed file makes this fail
instead of guessing. Run from the repo root; delete this file once it has run.
"""
from pathlib import Path

p = Path("ott_scanner.py")
s = p.read_text(encoding="utf-8")
orig = s


def sub(old, new):
    global s
    if s.count(old) != 1:
        raise SystemExit("anchor matched %d times: %r" % (s.count(old), old[:70]))
    s = s.replace(old, new)


sub("""Never acts on a forming candle, never emits buy-then-sell for the same pair a bar
apart, and pushes each signal to Telegram with entry / stop / 1:3 target.
Every time in the message is India Standard Time.""",
"""Never acts on a forming candle, never emits buy-then-sell for the same pair a bar
apart, and pushes each signal to Telegram with entry / stop / 1:3 target.
Every time in the message is India Standard Time.

Loss-aware mute: after a run of stopped setups it stops handing out new alerts
rather than feeding a losing streak. Judged on 45 days / 535 real signals first,
and only switched on because total R improved (+133R -> +236R).""")

sub("""    \"max_spread_pct\": 0.15,   # skip pairs whose bid-ask is wider than this
}""",
"""    \"max_spread_pct\": 0.15,   # skip pairs whose bid-ask is wider than this
    # Loss-aware mute. Measured on 45 days of live-logic signals (535 trades):
    # baseline +133R, worst run 38 stops in a row; with the mute +236R, worst run
    # 10, and it held in both halves of the window. Gates new alerts only - the
    # heartbeat, follow-ups and digest are untouched.
    \"mute_pair_stops\": 2,     # stopped setups in one pair ...
    \"mute_pair_hours\": 12,    # ... inside quiet_hours -> that pair rests this long
    \"quiet_stops\": 6,         # stopped setups book-wide ...
    \"quiet_hours\": 24,        # ... inside this window -> no new alerts till next digest
}""")

sub("""    state.data[\"__history__\"] = history[-500:]


def update_setups""",
"""    state.data[\"__history__\"] = history[-500:]


def next_digest_ms(ts_ms: int) -> int:
    \"\"\"The 00:03 IST digest that follows ts_ms, in ms.\"\"\"
    when = datetime.fromtimestamp(ts_ms / 1000, IST) + timedelta(days=1)
    when = when.replace(hour=0, minute=3, second=0, microsecond=0)
    return int(when.timestamp() * 1000)


def guard_check(state, cfg: dict, symbol: str | None = None,
                now: int | None = None) -> dict:
    \"\"\"Are new alerts paused? A run of stops is the only thing worth reacting to.

    pair mute : mute_pair_stops stops in the same pair inside quiet_hours ->
                that pair hands out no new alerts for mute_pair_hours
    quiet     : quiet_stops stops across the book inside quiet_hours -> no new
                alerts anywhere until the next 00:03 IST digest

    Counts real stops only, not targets, expiries or missed entries: a target is
    the setup working, and the rest never cost anything.
    \"\"\"
    now = now or int(time.time() * 1000)
    hours = float(cfg.get(\"quiet_hours\", 24) or 24)
    window = hours * 3600_000
    hist = state.data.get(\"__history__\") or []
    stops = [h for h in hist
             if h.get(\"result\") == \"stopped\" and (h.get(\"closed\") or 0) >= now - window]

    out = {\"stops\": len(stops), \"hours\": hours, \"quiet_until\": None,
           \"pair_until\": None, \"pair_stops\": 0, \"blocked\": False, \"reason\": None}

    need = int(cfg.get(\"quiet_stops\", 0) or 0)
    if need and len(stops) >= need:
        trigger = sorted(h[\"closed\"] for h in stops)[-need]
        until = next_digest_ms(trigger)
        if now < until:
            out[\"quiet_until\"] = until

    if symbol:
        mine = sorted(h[\"closed\"] for h in stops if h.get(\"symbol\") == symbol)
        out[\"pair_stops\"] = len(mine)
        need_pair = int(cfg.get(\"mute_pair_stops\", 0) or 0)
        if need_pair and len(mine) >= need_pair:
            until = int(mine[-1] + float(cfg.get(\"mute_pair_hours\", 12)) * 3600_000)
            if now < until:
                out[\"pair_until\"] = until

    if out[\"quiet_until\"]:
        out[\"blocked\"], out[\"reason\"] = True, \"quiet\"
    elif out[\"pair_until\"]:
        out[\"blocked\"], out[\"reason\"] = True, \"pair\"
    return out


def update_setups""")

sub("""    with_data = 0
    spread_skips = 0""",
"""    with_data = 0
    spread_skips = 0
    muted = 0""")

sub("""        if not state.allows(sym, sig[\"side\"], sig[\"bar_close_time\"], bar_ms, cfg):
            continue
        sig[\"symbol\"] = sym""",
"""        if not state.allows(sym, sig[\"side\"], sig[\"bar_close_time\"], bar_ms, cfg):
            continue
        guard = guard_check(state, cfg, sym)
        if guard[\"blocked\"]:
            muted += 1
            if verbose:
                if guard[\"reason\"] == \"quiet\":
                    print(\"  muted  %s %s - quiet mode, %d stops in %g hours, back %s\"
                          % (sym, sig[\"side\"], guard[\"stops\"], guard[\"hours\"],
                             ist_str(guard[\"quiet_until\"], \"%H:%M\")))
                else:
                    print(\"  muted  %s %s - %d stops in this pair, back %s\"
                          % (sym, sig[\"side\"], guard[\"pair_stops\"],
                             ist_str(guard[\"pair_until\"], \"%H:%M\")))
            continue
        sig[\"symbol\"] = sym""")

sub("""    update_setups(cfg, state, dry_run, verbose)

    quiet = None""",
"""    update_setups(cfg, state, dry_run, verbose)

    guard = guard_check(state, cfg)
    if guard[\"quiet_until\"] and not dry_run:
        if state.data.get(\"__quiet_notified__\") != guard[\"quiet_until\"]:
            token, chat = tg_token(), tg_chat()
            if token and chat:
                send_telegram(token, chat,
                              \"%d stops in the last %g hours - pausing new alerts until the \"
                              \"next digest (%s). Every setup is getting hit right now, better \"
                              \"to sit out than to feed it.\"
                              % (guard[\"stops\"], guard[\"hours\"],
                                 ist_str(guard[\"quiet_until\"], \"%H:%M\")))
            state.data[\"__quiet_notified__\"] = guard[\"quiet_until\"]
            if verbose:
                print(\"  quiet mode on: %d stops in %g hours\"
                      % (guard[\"stops\"], guard[\"hours\"]))

    quiet = None""")

sub("""        text = heartbeat_text(cfg, len(universe), with_data, found, quiet[0], quiet[1])
        if not dry_run and token and chat:""",
"""        text = heartbeat_text(cfg, len(universe), with_data, found, quiet[0], quiet[1])
        if guard[\"quiet_until\"]:
            text += (\"\\nnew alerts paused until %s (%d stops in %g hours)\"
                     % (ist_str(guard[\"quiet_until\"], \"%H:%M\"), guard[\"stops\"], guard[\"hours\"]))
        elif muted:
            text += \"\\n%d pair(s) resting after stops\" % muted
        if not dry_run and token and chat:""")

sub("""        print(\"scanned %d pairs, %d new signal(s)\" % (len(universe), len(found)))""",
"""        tail = \", %d muted\" % muted if muted else \"\"
        print(\"scanned %d pairs, %d new signal(s)%s\" % (len(universe), len(found), tail))""")

p.write_text(s, encoding="utf-8")
print("patched %d -> %d chars" % (len(orig), len(s)))
