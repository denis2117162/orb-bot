"""ORB options bot (paper). One trade per ETF per day, same-day at-the-money options.

Phases (run by GitHub Actions on a schedule; times ET):
  morning    start early, wait for 9:35, trade, manage until 14:30
  afternoon  pick up open positions, manage until 15:45, then close everything
  close      backup: close every open option position now
  dry        no orders: check account, data, contract lookup, quotes and sizing, then report

Rules (playbook, paper only until the owner approves live trading):
- First 5-minute candle (9:30-9:35 ET, IEX feed) closed up -> buy a call; down -> buy a put; flat -> no trade.
- Strike nearest the price, expiry today (next listed expiry if none today).
- Premium paid = RISK_PER_TRADE of the sizing equity (virtual $10k at 3% from 2026-11-27, ETFs only).
- Premarket high/low, prior-day and 5-day high/low, and VIX are noted on each trade (tracking only, not rules).
- Exit when the ETF hits the stop (far end of the first candle) or 10x the stop distance, else at 15:45 ET.
- Kill switch: equity 15% below its high -> no new trades, alert.
Keys come only from environment variables. Never printed.
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
SYMS = [x.strip() for x in os.environ.get("SYMBOLS", "SPY,QQQ,IWM").split(",") if x.strip()]
EXPERIMENT = {x.strip() for x in os.environ.get("EXPERIMENT_SYMBOLS", "").split(",") if x.strip()}
DAILY_LOSS_LIMIT = float(os.environ.get("DAILY_LOSS_LIMIT", "0.03"))


def label(sym):
    return f"{sym} (experiment)" if sym in EXPERIMENT else sym


def daily_loss_hit(base=None):
    """Playbook rule 2: at -3% on the day, no new entries. The day's P&L (only this bot trades the account) is
    measured against `base` (the sizing equity, e.g. the virtual account) when given."""
    try:
        a = get(TRADE, "/v2/account")
        eq, last = float(a["equity"]), float(a.get("last_equity") or a["equity"])
        ref = base or last
        return ref > 0 and (eq - last) / ref <= -DAILY_LOSS_LIMIT, (eq - last) / ref if ref > 0 else 0.0
    except Exception as e:
        log(f"daily-loss check error: {e}"); return False, 0.0
RISK = float(os.environ.get("RISK_PER_TRADE", "0.01"))
# Optional virtual account: size trades as if the account held VIRTUAL_START dollars on VIRTUAL_SINCE,
# plus the realized P&L of this bot's own trades since then. The real paper balance is ignored for sizing.
VIRTUAL_START = float(os.environ.get("VIRTUAL_START", "0") or 0)
VIRTUAL_SINCE = os.environ.get("VIRTUAL_SINCE", "")
# If the budget buys zero contracts but one contract costs at most this multiple of the budget, buy one anyway.
MIN_ONE_MULT = float(os.environ.get("MIN_ONE_MULT", "1.0") or 1.0)
# Premium-decay time stop: if the option is still below its fill price this many minutes after entry, sell.
TIME_STOP_MIN = float(os.environ.get("TIME_STOP_MIN", "90") or 0)
MODE = os.environ.get("MODE", "PAPER").upper()
TRADE = "https://paper-api.alpaca.markets"
DATA = "https://data.alpaca.markets"
KEY, SECRET = os.environ.get("ALPACA_KEY_ID", ""), os.environ.get("ALPACA_SECRET_KEY", "")
TG_TOKEN, TG_CHAT = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(), os.environ.get("TELEGRAM_CHAT_ID", "").strip()
HDR = {"APCA-API-KEY-ID": KEY, "APCA-API-SECRET-KEY": SECRET}
TAG = "orbd"


# ------------------------------------------------------------------ plumbing
def now():
    return datetime.now(ET)


def log(msg):
    print(f"[{now():%Y-%m-%d %H:%M:%S %Z}] {msg}", flush=True)


def req(method, url, body=None, tries=4):
    """HTTP with retries. 429 (rate limit: the request was not processed, so a retry can't double an order) backs
    off up to ~2.5 min in total, honouring Retry-After; other errors retry `tries` times briefly."""
    data = json.dumps(body).encode() if body is not None else None
    h = dict(HDR, **({"Content-Type": "application/json"} if data else {}))
    k, k429 = 0, 0
    while True:
        try:
            r = urllib.request.Request(url, data=data, headers=h, method=method)
            with urllib.request.urlopen(r, timeout=20) as resp:
                txt = resp.read().decode()
                return json.loads(txt) if txt else {}
        except urllib.error.HTTPError as e:
            msg = e.read().decode()[:300]
            if e.code == 429 and k429 < 8:
                wait = e.headers.get("Retry-After") if e.headers else None
                time.sleep(min(30, float(wait)) if wait and wait.replace(".", "").isdigit() else min(30, 3 * 2 ** k429))
                k429 += 1
                continue
            if e.code in (500, 502, 503, 504) and k < tries - 1:
                time.sleep(2 + 2 * k); k += 1
                continue
            raise RuntimeError(f"{method} {url.split('?')[0]} -> HTTP {e.code}: {msg}")
        except (urllib.error.URLError, TimeoutError) as e:
            if k < tries - 1:
                time.sleep(2 + 2 * k); k += 1
                continue
            raise RuntimeError(f"{method} {url.split('?')[0]} -> {e}")


def get(base, path, **params):
    q = ("?" + urllib.parse.urlencode(params)) if params else ""
    return req("GET", base + path + q)


def tg(text):
    log("TG: " + text.replace("\n", " | "))
    if not (TG_TOKEN and TG_CHAT):
        return
    try:
        body = json.dumps({"chat_id": TG_CHAT, "text": text}).encode()
        r = urllib.request.Request(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", data=body,
                                   headers={"Content-Type": "application/json"})
        urllib.request.urlopen(r, timeout=15).read()
    except Exception as e:  # alerts must never crash the bot
        log(f"telegram failed: {e}")


def sleep_until(t: datetime):
    while True:
        s = (t - now()).total_seconds()
        if s <= 0:
            return
        time.sleep(min(s, 30))


# ------------------------------------------------------------------ market data
def first_candle(sym, d: date):
    st = datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET)
    js = get(DATA, "/v2/stocks/bars", symbols=sym, timeframe="5Min", feed="iex",
             start=st.isoformat(), end=(st + timedelta(minutes=5)).isoformat(), limit=10)
    bars = (js.get("bars") or {}).get(sym) or []
    b = [x for x in bars if datetime.fromisoformat(x["t"].replace("Z", "+00:00")).astimezone(ET) == st]
    return b[0] if b else None


def premarket_levels(sym, d: date):
    """High/low from 4:00 to 9:30 ET. SIP (free up to 15 min ago) plus IEX for the last minutes. Note only."""
    st = datetime(d.year, d.month, d.day, 4, 0, tzinfo=ET); en = st.replace(hour=9, minute=30)
    hs, ls = [], []
    for feed, end in (("sip", min(en, now() - timedelta(minutes=16))), ("iex", en)):
        if end <= st:
            continue
        try:
            js = get(DATA, "/v2/stocks/bars", symbols=sym, timeframe="5Min", feed=feed,
                     start=st.isoformat(), end=end.isoformat(), limit=200)
            for x in (js.get("bars") or {}).get(sym) or []:
                if datetime.fromisoformat(x["t"].replace("Z", "+00:00")).astimezone(ET) < en:
                    hs.append(x["h"]); ls.append(x["l"])
        except Exception as e:
            log(f"premarket {sym} {feed}: {e}")
    return (max(hs), min(ls)) if hs else (None, None)


def recent_levels(sym, d: date):
    """Prior-day and 5-day high/low from daily SIP bars ending yesterday (free: older than 15 min). Note only."""
    try:
        js = get(DATA, "/v2/stocks/bars", symbols=sym, timeframe="1Day", feed="sip", adjustment="split",
                 start=(d - timedelta(days=14)).isoformat(),
                 end=datetime(d.year, d.month, d.day, tzinfo=ET).isoformat(), limit=20)
        b = [x for x in (js.get("bars") or {}).get(sym) or [] if x["t"][:10] < d.isoformat()][-5:]
        if not b:
            return {}
        return {"pdh": b[-1]["h"], "pdl": b[-1]["l"], "h5": max(x["h"] for x in b), "l5": min(x["l"] for x in b)}
    except Exception as e:
        log(f"recent levels {sym}: {e}"); return {}


def vix_close():
    """Last VIX close from Cboe's free public daily file (note only)."""
    try:
        with urllib.request.urlopen("https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv",
                                    timeout=20) as r:
            last = r.read().decode().strip().splitlines()[-1].split(",")
        return last[0], float(last[4])
    except Exception as e:
        log(f"VIX: {e}"); return None, None


def level_note(p, q):
    """Where the entry sits vs yesterday's and the 5-day high/low, in the trade's direction. Tracking only."""
    r = p.get("recent") or {}
    if not r:
        return "recent levels n/a"
    if p["side"] == 1:
        return f"vs prior-day high {r['pdh']:.2f} {'past' if q > r['pdh'] else 'below'}, 5-day high {r['h5']:.2f}"
    return f"vs prior-day low {r['pdl']:.2f} {'past' if q < r['pdl'] else 'above'}, 5-day low {r['l5']:.2f}"


def pm_note(p, q):
    """'past PM high' etc. for an entry at price q. Tracking only (pre-registered test PC failed 2025)."""
    lvl = p.get("pmh") if p["side"] == 1 else p.get("pml")
    if lvl is None:
        return "PM level n/a"
    past = p["side"] * (q - lvl) > 0
    return f"{'past' if past else 'inside'} PM {'high' if p['side'] == 1 else 'low'} {lvl:.2f}"


def last_price(syms):
    js = get(DATA, "/v2/stocks/trades/latest", symbols=",".join(syms), feed="iex")
    return {s: float(v["p"]) for s, v in (js.get("trades") or {}).items()}


def pick_contract(sym, cp, price, d: date):
    for dd in range(0, 6):
        exp = d + timedelta(days=dd)
        js = get(TRADE, "/v2/options/contracts", underlying_symbols=sym, expiration_date=exp.isoformat(),
                 type="call" if cp == "C" else "put", strike_price_gte=f"{price * 0.97:.2f}",
                 strike_price_lte=f"{price * 1.03:.2f}", limit=200)
        cs = [c for c in js.get("option_contracts", []) if c.get("tradable", True)]
        if cs:
            return min(cs, key=lambda c: abs(float(c["strike_price"]) - price))
    return None


def cheaper_strikes(occ, sym, cp, price):
    """Same expiry, strikes moving out of the money (calls up, puts down), nearest first, within 3% of price."""
    exp = datetime.strptime(occ[len(occ) - 15:len(occ) - 9], "%y%m%d").date()
    js = get(TRADE, "/v2/options/contracts", underlying_symbols=sym, expiration_date=exp.isoformat(),
             type="call" if cp == "C" else "put", strike_price_gte=f"{price * 0.97:.2f}",
             strike_price_lte=f"{price * 1.03:.2f}", limit=200)
    cur = int(occ[-8:]) / 1000
    cs = [c for c in js.get("option_contracts", []) if c.get("tradable", True)]
    if cp == "C":
        cs = sorted([c for c in cs if float(c["strike_price"]) > cur], key=lambda c: float(c["strike_price"]))
    else:
        cs = sorted([c for c in cs if float(c["strike_price"]) < cur], key=lambda c: -float(c["strike_price"]))
    return [c["symbol"] for c in cs]


def option_quote(occ):
    js = get(DATA, "/v1beta1/options/snapshots", symbols=occ, feed="indicative")
    q = ((js.get("snapshots") or {}).get(occ) or {}).get("latestQuote") or {}
    return float(q.get("bp") or 0), float(q.get("ap") or 0)


# ------------------------------------------------------------------ account and safety
def account():
    a = get(TRADE, "/v2/account")
    if not a.get("account_number", "").startswith("PA") and MODE != "LIVE":
        raise SystemExit("Not a paper account and MODE is not LIVE. Stopping.")
    return a


def bot_realized_pnl(since: str):
    """Realized P&L of this bot's filled option orders since `since` (YYYY-MM-DD), in dollars."""
    st = datetime.fromisoformat(since).replace(tzinfo=ET)
    total, after = 0.0, st.isoformat()
    while True:
        batch = get(TRADE, "/v2/orders", status="closed", after=after, limit=500, direction="asc")
        for o in batch:
            if not o.get("client_order_id", "").startswith(TAG + "-") or o.get("status") != "filled":
                continue
            amt = float(o["filled_qty"]) * float(o["filled_avg_price"]) * 100
            total += amt if o["side"] == "sell" else -amt
        if len(batch) < 500:
            return total
        after = batch[-1]["submitted_at"]


SHADOW_START = float(os.environ.get("SHADOW_START", "0") or 0)
SHADOW_SINCE = os.environ.get("SHADOW_SINCE", "")
SHADOW_RISK = float(os.environ.get("SHADOW_RISK", "0.10"))
SHADOW_MIN_ONE = float(os.environ.get("SHADOW_MIN_ONE", "1.5"))


def shadow_replay():
    """Replay this bot's real fills through small-account rules: each trade's % return applied to what the
    small account could have bought (floor(budget / cost), or 1 contract if it costs <= SHADOW_MIN_ONE x budget)."""
    if not (SHADOW_START and SHADOW_SINCE):
        return None
    st = datetime.fromisoformat(SHADOW_SINCE).replace(tzinfo=ET)
    orders = [o for o in get(TRADE, "/v2/orders", status="closed", after=st.isoformat(), limit=500, direction="asc")
              if o.get("client_order_id", "").startswith(TAG + "-") and o.get("status") == "filled"]
    buys = {}
    eq, n, skipped = SHADOW_START, 0, 0
    for o in orders:
        px = float(o["filled_avg_price"])
        if o["side"] == "buy":
            buys[o["symbol"]] = px
        elif o["symbol"] in buys:
            b = buys.pop(o["symbol"]); cost = b * 100; budget = SHADOW_RISK * eq
            q = math.floor(budget / cost) or (1 if cost <= SHADOW_MIN_ONE * budget else 0)
            if q == 0:
                skipped += 1; continue
            eq += q * cost * (px / b - 1); n += 1
    return eq, n, skipped


def sizing_equity(real_equity):
    if VIRTUAL_START > 0 and VIRTUAL_SINCE:
        return VIRTUAL_START + bot_realized_pnl(VIRTUAL_SINCE)
    return real_equity


def shadow_line():
    try:
        r = shadow_replay()
    except Exception as e:
        return f"\n$2k replay error: {e}"
    if not r:
        return ""
    eq, n, sk = r
    return (f"\n$2k replay (same fills, {SHADOW_RISK:.0%} per trade, 1 contract up to {SHADOW_MIN_ONE}x budget): "
            f"${eq:,.2f} from ${SHADOW_START:,.0f} since {SHADOW_SINCE} ({n} trades taken, {sk} too expensive)")


def kill_switch(equity):
    try:
        h = get(TRADE, "/v2/account/portfolio/history", period="1A", timeframe="1D")
        hwm = max([x for x in h.get("equity", []) if x] + [equity])
    except Exception:
        hwm = equity
    return equity < 0.85 * hwm, hwm


def option_positions():
    return [p for p in get(TRADE, "/v2/positions") if p.get("asset_class") == "us_option"]


def sell_all(occ, qty, why):
    o = req("POST", TRADE + "/v2/orders", {"symbol": occ, "qty": str(qty), "side": "sell", "type": "market",
                                         "time_in_force": "day", "client_order_id": f"{TAG}-x-{why}-{int(time.time())}"})
    return wait_fill(o["id"], 60)


def wait_fill(oid, secs):
    t0 = time.time()
    while time.time() - t0 < secs:
        o = get(TRADE, f"/v2/orders/{oid}")
        if o["status"] == "filled":
            return o
        if o["status"] in ("canceled", "expired", "rejected"):
            return o
        time.sleep(2)
    return get(TRADE, f"/v2/orders/{oid}")


# ------------------------------------------------------------------ trading
def plan_today(d: date, dry=False):
    plans = []
    for sym in SYMS:
        b = first_candle(sym, d)
        if not b:
            log(f"{sym}: no 9:30 candle"); continue
        side = 1 if b["c"] > b["o"] else -1 if b["c"] < b["o"] else 0
        if side == 0:
            plans.append({"sym": sym, "skip": "flat first candle"}); continue
        stop = b["l"] if side == 1 else b["h"]
        plans.append({"sym": sym, "side": side, "stop": stop, "candle": b})
    return plans


def enter(plan, equity, d, dry=False, px=None):
    sym, side = plan["sym"], plan["side"]
    px = px if px is not None else last_price([sym])[sym]
    risk = side * (px - plan["stop"])
    if risk <= 0:
        return {**plan, "skip": f"price {px:.2f} already beyond the stop {plan['stop']:.2f}"}
    target = px + side * 10 * risk
    cp = "C" if side == 1 else "P"
    if plan.get("occ"):
        occ = plan["occ"]
    else:
        c = pick_contract(sym, cp, px, d)
        if not c:
            return {**plan, "skip": "no contract found"}
        occ = c["symbol"]
    bid, ask = option_quote(occ)
    if ask <= 0:
        return {**plan, "skip": f"no quote for {occ}"}
    budget = RISK * equity
    qty = math.floor(budget / (ask * 100))
    stretched, stepped = False, None
    if qty < 1:  # too expensive: first step to the nearest strike out of the money that fits the budget
        try:
            for alt in cheaper_strikes(occ, sym, cp, px):
                b2, a2 = option_quote(alt)
                if a2 > 0 and math.floor(budget / (a2 * 100)) >= 1:
                    stepped = f"{occ} cost ${ask * 100:,.0f}, used {alt}"
                    occ, bid, ask = alt, b2, a2
                    qty = math.floor(budget / (a2 * 100))
                    break
        except Exception as e:
            log(f"strike step error {occ}: {e}")
    if qty < 1 and ask * 100 <= MIN_ONE_MULT * budget:  # fallback: one contract of the original strike
        qty, stretched = 1, True
    info = {**plan, "entry_px": px, "target": target, "occ": occ, "bid": bid, "ask": ask, "qty": qty,
            "premium": qty * ask * 100, "stretched": stretched, "stepped": stepped}
    if qty < 1:
        return {**info, "skip": f"one contract costs ${ask * 100:,.0f}, more than {MIN_ONE_MULT:.1f}x the "
                                f"{RISK:.0%} budget (${RISK * equity:,.0f})"}
    if dry:
        return {**info, "dry": True}
    # Up to 3 tries, 15 s each: re-quote and re-price, never paying more than 10% over the first quote.
    cap = round(ask * 1.10 + 0.05, 2)
    o, tries, last_limit = None, 0, None
    for tries in range(1, 4):
        if tries > 1:
            _, ask_now = option_quote(occ)
            ask = max(ask, ask_now) if ask_now > 0 else ask
        limit = min(round(ask * 1.02 + 0.03, 2), cap)
        if last_limit is not None and limit <= last_limit:
            limit = min(round(last_limit + 0.05, 2), cap)
        last_limit = limit
        cid = f"{TAG}-{sym}-{cp}-s{plan['stop']:.2f}-t{target:.2f}-{int(time.time())}"
        o = req("POST", TRADE + "/v2/orders", {"symbol": occ, "qty": str(qty), "side": "buy", "type": "limit",
                                             "limit_price": f"{limit:.2f}", "time_in_force": "day", "client_order_id": cid})
        o = wait_fill(o["id"], 15)
        if o["status"] == "filled":
            break
        try:
            req("DELETE", TRADE + f"/v2/orders/{o['id']}")
        except Exception:
            pass
        time.sleep(1)
        o = get(TRADE, f"/v2/orders/{o['id']}")
        if o["status"] == "filled":  # filled while canceling
            break
        if limit >= cap:
            break
    info["tries"] = tries
    if o is None or o["status"] != "filled":
        return {**info, "skip": f"buy not filled after {tries} tries (last limit ${last_limit:.2f}, cap ${cap:.2f}); canceled"}
    info["fill"] = float(o["filled_avg_price"]); info["qty"] = int(float(o["filled_qty"]))
    info["entry_time"] = datetime.fromisoformat(o["filled_at"].replace("Z", "+00:00")).astimezone(ET)
    return info


def manage(trades, until: datetime):
    try:
        return _manage(trades, until)
    except Exception as e:
        tg(f"Manager error: {e}. Restarting the watch loop.")
        time.sleep(5)
        return _manage(trades, until)


def _manage(trades, until: datetime):
    open_t = [t for t in trades if "fill" in t and "exit" not in t]
    while open_t and now() < until:
        manage_step(open_t)
        open_t = [t for t in open_t if "exit" not in t]
        time.sleep(10)
    return open_t


def manage_step(open_t):
    """One pass: check stop, target and the time stop for each open trade."""
    if not open_t:
        return
    try:
        px = last_price([t["sym"] for t in open_t])
    except Exception as e:
        log(f"price error: {e}"); return
    for t in open_t:
        p = px.get(t["sym"])
        if p is None or "exit" in t:
            continue
        s = t["side"]
        why = "stop" if s * (p - t["stop"]) <= 0 else "target" if s * (p - t["target"]) >= 0 else None
        if why is None and TIME_STOP_MIN and t.get("entry_time") and not t.get("time_checked") \
                and t["entry_time"] + timedelta(minutes=TIME_STOP_MIN) <= now() \
                <= t["entry_time"] + timedelta(minutes=TIME_STOP_MIN + 10):
            t["time_checked"] = True
            try:
                bid, ask = option_quote(t["occ"])
                mid = (bid + ask) / 2 if bid > 0 and ask > 0 else bid
                if mid < t["fill"]:
                    why = "time stop"
                    log(f"{t['occ']}: {TIME_STOP_MIN:.0f} min after entry, worth {mid:.2f} < paid {t['fill']:.2f}")
            except Exception as e:
                log(f"time-stop quote error {t['occ']}: {e}")
        if why:
            try:
                o = sell_all(t["occ"], t["qty"], why.replace(" ", ""))
            except Exception as e:
                log(f"sell error {t['occ']}: {e}")
                tg(f"SELL FAILED {label(t['sym'])} {t['occ']} ({why}): {e}. Retrying in 10 s.")
                continue
            t["exit"] = float(o.get("filled_avg_price") or 0); t["why"] = why
            pnl = (t["exit"] - t["fill"]) * 100 * t["qty"]
            tg(f"EXIT {label(t['sym'])} {t['occ']} ({why} at {p:.2f})\nsold {t['qty']} @ {t['exit']:.2f}, "
               f"bought @ {t['fill']:.2f}\nP&L ${pnl:,.0f} ({(t['exit'] / t['fill'] - 1):+.0%})")


def breakout_entries(today, equity):
    """Arm each ETF at 9:35 (direction, stop, contract), then buy only if the ETF trades beyond the first
    candle's high (calls) or low (puts) before 10:30 ET. Open trades are managed during the wait."""
    vd, vx = vix_close()
    armed, msg = [], ["9:35 ET first candles (waiting for a breakout until 10:30 ET):"
                      + (f"\nVIX last close {vx:.2f} ({vd})" if vx else "")]
    for p in plan_today(today):
        if p.get("skip"):
            msg.append(f"{label(p['sym'])}: no trade ({p['skip']})"); continue
        b = p["candle"]
        p["level"] = b["h"] if p["side"] == 1 else b["l"]
        p["pmh"], p["pml"] = premarket_levels(p["sym"], today)
        p["recent"] = recent_levels(p["sym"], today)
        cp = "C" if p["side"] == 1 else "P"
        try:
            c = pick_contract(p["sym"], cp, float(b["c"]), today)
            p["occ"] = c["symbol"] if c else None
        except Exception as e:
            p["occ"] = None; log(f"contract error {p['sym']}: {e}")
        if not p["occ"]:
            msg.append(f"{p['sym']}: no contract found"); continue
        armed.append(p)
        msg.append(f"{label(p['sym'])}: {'CALL' if p['side'] == 1 else 'PUT'} {p['occ']} if it trades "
                   f"{'above' if p['side'] == 1 else 'below'} {p['level']:.2f} (stop {p['stop']:.2f}; "
                   f"PM high {p['pmh'] or 0:.2f} / low {p['pml'] or 0:.2f}; "
                   f"prior day {p['recent'].get('pdh', 0):.2f} / {p['recent'].get('pdl', 0):.2f}; "
                   f"5-day {p['recent'].get('h5', 0):.2f} / {p['recent'].get('l5', 0):.2f})")
    tg("\n".join(msg))
    entered = []
    deadline = now().replace(hour=10, minute=30, second=0, microsecond=0)
    while armed and now() < deadline:
        try:
            px = last_price([p["sym"] for p in armed])
        except Exception as e:
            log(f"price error: {e}"); time.sleep(5); continue
        for p in list(armed):
            q = px.get(p["sym"])
            if q is None or p["side"] * (q - p["level"]) <= 0:
                continue
            armed.remove(p)
            hit, dd = daily_loss_hit(equity)
            if hit:
                tg(f"{label(p['sym'])} broke out at {q:.2f} but no trade: account is {dd:.1%} on the day "
                   f"(daily loss limit {DAILY_LOSS_LIMIT:.0%})")
                continue
            try:
                t = enter(p, equity, today, px=q)
            except Exception as e:
                t = {**p, "skip": f"error: {e}"}
            if t.get("skip"):
                tg(f"{label(p['sym'])} broke out at {q:.2f} but no trade: {t['skip']}")
            else:
                entered.append(t)
                tg(f"ENTRY {label(t['sym'])} breakout at {q:.2f}: BUY {t['qty']} {t['occ']} @ {t['fill']:.2f} "
                   f"(${t['fill'] * 100 * t['qty']:,.0f}{', min-1-contract rule' if t.get('stretched') else ''}"
                   f"{'; ATM too expensive: ' + t['stepped'] if t.get('stepped') else ''}); "
                   f"stop {t['stop']:.2f}, target {t['target']:.2f}; {pm_note(p, q)}; {level_note(p, q)}")
        manage_step([t for t in entered if "exit" not in t])
        time.sleep(5)
    if armed:
        tg("No breakout by 10:30 ET, no trade: " + ", ".join(label(p["sym"]) for p in armed))


def rebuild_open():
    """Afternoon: rebuild open trades from today's filled buy orders (stop/target are in the client id)."""
    pos = {p["symbol"]: p for p in option_positions()}
    d0 = now().replace(hour=0, minute=0, second=0, microsecond=0)
    orders = get(TRADE, "/v2/orders", status="all", after=d0.isoformat(), limit=200, direction="asc")
    out = []
    for o in orders:
        cid = o.get("client_order_id", "")
        if not cid.startswith(TAG + "-") or o["side"] != "buy" or o["status"] != "filled" or o["symbol"] not in pos:
            continue
        _, sym, cp, s, tt, _ = cid.split("-")
        out.append({"sym": sym, "side": 1 if cp == "C" else -1, "stop": float(s[1:]), "target": float(tt[1:]),
                    "occ": o["symbol"], "qty": int(float(pos[o["symbol"]]["qty"])), "fill": float(o["filled_avg_price"]),
                    "entry_time": datetime.fromisoformat(o["filled_at"].replace("Z", "+00:00")).astimezone(ET)})
    return out


def close_everything(why):
    res = []
    for p in option_positions():
        q = int(float(p["qty"]))
        if q > 0:
            o = sell_all(p["symbol"], q, why)
            res.append(f"{p['symbol']} x{q} @ {o.get('filled_avg_price')}, P&L ${float(p.get('unrealized_pl') or 0):,.0f}")
    return res


# ------------------------------------------------------------------ phases
def main(phase):
    log(f"MODE: {MODE} | phase {phase} | risk per trade {RISK:.1%}")
    if MODE != "PAPER":
        raise SystemExit("This bot only runs in PAPER mode until the owner approves live trading.")
    a = account()
    real_equity = float(a["equity"])
    equity = sizing_equity(real_equity)
    virt = VIRTUAL_START > 0 and VIRTUAL_SINCE
    if virt:
        log(f"virtual account: started ${VIRTUAL_START:,.0f} on {VIRTUAL_SINCE}, now ${equity:,.2f} "
            f"(real paper equity ${real_equity:,.0f})")
    today = now().date()
    clock = get(TRADE, "/v2/clock")
    cal = get(TRADE, "/v2/calendar", start=today.isoformat(), end=today.isoformat())
    is_trading_day = bool(cal) and cal[0]["date"] == today.isoformat()

    if phase == "status":
        d0 = now().replace(hour=0, minute=0, second=0, microsecond=0)
        orders = get(TRADE, "/v2/orders", status="all", after=d0.isoformat(), limit=200, direction="asc")
        for o in orders:
            log(f"ORDER {o['symbol']} {o['side']} {o['type']} qty {o['qty']} limit {o.get('limit_price')} "
                f"status {o['status']} filled {o.get('filled_qty')} @ {o.get('filled_avg_price')} "
                f"submitted {o.get('submitted_at')} canceled {o.get('canceled_at')} cid {o.get('client_order_id')}")
        px = last_price(SYMS)
        for sym in SYMS:
            log(f"PREMARKET {sym} {today}: high/low {premarket_levels(sym, today)}; recent {recent_levels(sym, today)}")
        log(f"VIX {vix_close()}")
        for p in option_positions():
            log(f"POSITION {p['symbol']} qty {p['qty']} avg {p['avg_entry_price']} now {p.get('current_price')} "
                f"P&L {p.get('unrealized_pl')}")
        for o in orders:
            cid = o.get("client_order_id", "")
            if cid.startswith(TAG + "-") and o["side"] == "buy" and o["status"] == "filled":
                _, sym, cp, st, tt, _ = cid.split("-")
                log(f"LEVELS {sym} {cp}: ETF now {px.get(sym)} stop {st[1:]} target {tt[1:]}")
        for occ in sorted({o['symbol'] for o in orders}):
            try:
                b, a_ = option_quote(occ)
                log(f"QUOTE now {occ} bid {b} ask {a_}")
            except Exception as e:
                log(f"quote error {occ}: {e}")
        return

    if phase == "dry":
        d = today if is_trading_day else date.fromisoformat(
            get(TRADE, "/v2/calendar", start=(today - timedelta(days=7)).isoformat(), end=today.isoformat())[-1]["date"])
        plans = plan_today(d)
        lines = [f"MODE: {MODE} | DRY RUN (no orders)",
                 f"Sizing off {'VIRTUAL' if virt else 'real'} equity ${equity:,.2f}, {RISK:.0%} per trade",
                 f"Market open now: {clock['is_open']}. Using first candles from {d}"]
        nxt = date.fromisoformat(clock["next_open"][:10])
        for p in plans:
            if p.get("skip"):
                lines.append(f"{p['sym']}: {p['skip']}"); continue
            r = enter(p, equity, nxt, dry=True)
            if r.get("skip"):
                lines.append(f"{p['sym']}: {r['skip']}")
            else:
                lines.append(f"{p['sym']}: {'CALL' if p['side'] == 1 else 'PUT'} {r['occ']} ask ${r['ask']:.2f} -> "
                             f"{r['qty']} contracts (${r['premium']:,.0f}{', min-1 rule' if r.get('stretched') else ''}); "
                             f"stop {p['stop']:.2f}, target {r['target']:.2f}")
        tg("\n".join(lines))
        return

    if not is_trading_day:
        log("Market closed today. Nothing to do."); return

    if phase == "close":
        res = close_everything("backup")
        tg("Backup close: " + ("; ".join(res) if res else "nothing open"))
        return

    close_t = datetime.combine(today, datetime.strptime(cal[0]["close"], "%H:%M").time(), ET) if is_trading_day else None
    exit_t = close_t - timedelta(minutes=15) if close_t else None

    if phase == "auto":
        budget_end = now() + timedelta(minutes=335)  # stay under GitHub's 6-hour job limit
        nine45 = now().replace(hour=9, minute=45, second=0, microsecond=0)
        d0 = now().replace(hour=0, minute=0, second=0, microsecond=0)
        entered = [o for o in get(TRADE, "/v2/orders", status="all", after=d0.isoformat(), limit=200)
                   if o.get("client_order_id", "").startswith(TAG + "-") and o["side"] == "buy"]
        if not entered and now() < nine45:
            killed, hwm = kill_switch(real_equity) if not virt else (False, equity)
            if virt and equity < 50:
                tg(f"Virtual account is down to ${equity:,.2f}. No trades. Waiting for the owner."); return
            if killed:
                tg(f"KILL SWITCH: equity ${equity:,.0f} is more than 15% below its high ${hwm:,.0f}. No trades."); return
            tg(f"MODE: {MODE}\nORB bot is up. {'Virtual account' if virt else 'Equity'} ${equity:,.2f}, "
               f"{RISK:.0%} per trade (${RISK * equity:,.0f}). Waiting for the 9:35 ET candle.")
            sleep_until(now().replace(hour=9, minute=35, second=4, microsecond=0))
            # another run may have entered while this one waited in line
            again = [o for o in get(TRADE, "/v2/orders", status="all", after=d0.isoformat(), limit=200)
                     if o.get("client_order_id", "").startswith(TAG + "-") and o["side"] == "buy"]
            if not again:
                breakout_entries(today, equity)
        elif not entered and now() >= nine45 and now() < exit_t:
            log("No entries today and it is past 9:45 ET. Nothing to trade.")
        trades = rebuild_open()
        if trades:
            log(f"managing {len(trades)} open position(s) until {min(exit_t, budget_end):%H:%M} ET")
            manage(trades, min(exit_t, budget_end))
        if now() >= exit_t - timedelta(minutes=1) or (not rebuild_open() and now() >= exit_t - timedelta(minutes=30)):
            res = close_everything("eod")
            if entered or res:
                end_eq = sizing_equity(float(account()["equity"]))
                tg("End of day: " + ("; ".join(res) if res else "nothing left open") +
                   (f"\nVirtual account ${end_eq:,.2f} (started ${VIRTUAL_START:,.0f} on {VIRTUAL_SINCE})" if virt
                    else f"\nPaper equity ${end_eq:,.0f}") + shadow_line())
        elif rebuild_open():
            log("Time budget used; the next scheduled run takes over.")
        return

    if phase == "morning":
        if now() > now().replace(hour=9, minute=45, second=0, microsecond=0):
            tg("Morning job started after 9:45 ET, too late for the 9:35 entry. No trades today."); return
        d0 = now().replace(hour=0, minute=0, second=0, microsecond=0)
        prior = [o for o in get(TRADE, "/v2/orders", status="all", after=d0.isoformat(), limit=200)
                 if o.get("client_order_id", "").startswith(TAG + "-") and o["side"] == "buy"]
        if prior:
            log("Entries already placed today by another run. Not entering again."); return
        killed, hwm = kill_switch(real_equity) if not virt else (False, equity)
        if virt and equity < 50:
            tg(f"Virtual account is down to ${equity:,.2f}. No trades. Waiting for the owner."); return
        if killed:
            tg(f"KILL SWITCH: equity ${equity:,.0f} is more than 15% below its high ${hwm:,.0f}. No trades. Waiting for the owner.")
            return
        tg(f"MODE: {MODE}\nORB bot is up. {'Virtual account' if virt else 'Equity'} ${equity:,.2f}, "
           f"{RISK:.0%} per trade (${RISK * equity:,.0f}). Waiting for the 9:35 ET candle.")
        sleep_until(now().replace(hour=9, minute=35, second=4, microsecond=0))
        plans = plan_today(today)
        trades = []
        for p in plans:
            if p.get("skip"):
                trades.append(p); continue
            try:
                trades.append(enter(p, equity, today))
            except Exception as e:
                trades.append({**p, "skip": f"error: {e}"})
        msg = ["9:35 ET entries:"]
        for t in trades:
            if t.get("skip"):
                msg.append(f"{t['sym']}: no trade ({t['skip']})")
            else:
                msg.append(f"{t['sym']}: BUY {t['qty']} {t['occ']} @ {t['fill']:.2f} (${t['fill'] * 100 * t['qty']:,.0f}"
                           f"{', over budget: min-1-contract rule' if t.get('stretched') else ''}); "
                           f"ETF {t['entry_px']:.2f}, stop {t['stop']:.2f}, target {t['target']:.2f}")
        tg("\n".join(msg))
        hand_off = now().replace(hour=14, minute=30, second=0, microsecond=0)
        if exit_t <= hand_off:  # early close: the morning job finishes the day itself
            manage(trades, exit_t)
            res = close_everything("eod")
            tg("End of day (early close): " + ("; ".join(res) if res else "nothing open"))
            return
        manage(trades, hand_off)
        log("Morning phase done; afternoon job takes over.")
        return

    if phase == "afternoon":
        if exit_t <= now().replace(hour=14, minute=30, second=0, microsecond=0):
            log("Early close day: the morning job handled the exit."); return
        sleep_until(now().replace(hour=14, minute=31, second=0, microsecond=0))
        trades = rebuild_open()
        log(f"open trades picked up: {len(trades)}")
        manage(trades, exit_t)
        res = close_everything("eod")
        a2 = account()
        end_eq = sizing_equity(float(a2["equity"]))
        tg("End of day: " + ("; ".join(res) if res else "no positions left at 15:45") +
           (f"\nVirtual account ${end_eq:,.2f} (started ${VIRTUAL_START:,.0f} on {VIRTUAL_SINCE})" if virt
            else f"\nEquity ${end_eq:,.0f} (start ${equity:,.0f})"))
        return


if __name__ == "__main__":
    try:
        main(sys.argv[1] if len(sys.argv) > 1 else "dry")
    except SystemExit:
        raise
    except Exception as e:
        tg(f"BOT ERROR ({sys.argv[1] if len(sys.argv) > 1 else 'dry'}): {e}")
        raise
