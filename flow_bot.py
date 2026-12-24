"""Flow bot (paper): an Astro-style options-flow trader.

  DESK     every 5 minutes, a market lean (CALLS / PUTS / NEUTRAL) from four votes: SPY vs its VWAP, SPY's move since
           the open, sector breadth (11 SPDR sector ETFs above VWAP), and volatility (VIXY rising or falling).
  SCANNER  for each name, big option orders (>= $10k premium) near the money, split into buys and sells by the tick
           test: the 12 stocks on this week's contracts (strikes within 2%), SPY and QQQ on same-day (0DTE) contracts
           (strikes within 1%). A surge = net bullish (or bearish) big-order premium >= FLOW_MULT (2) x that name's
           normal for the same time of day (median of the prior 20 days) AND the signal side's big buying >= 2x the
           other side's. Scans the bars from 9:30 to 13:55.
  GATE     the name is on the trade's side of its VWAP; the market is too (SPY for stocks, the other ETF for SPY/QQQ);
           relative strength (stocks: beat/trail SPY since the open; SPY/QQQ: up/down on the day); the Desk leans the
           same way (|lean| >= 2). Strongest surge first; max MAX_TRADES a day; one per name.
  PLAN     contract (at-the-money, this week's expiry), entry, stop and two targets from LEVELS: prior-day high/low/
           close, premarket high/low, 5-day high/low, opening-range high/low, VWAP, 9/20 EMA (5-min), 50/200-day
           SMA, the day's expected move (from at-the-money implied volatility), and the call wall / put wall
           (largest open interest above / below the price).
  EXITS    EXIT_MODE=option (default): option +100% (resting limit sell) or -50% (stop), else 15:45 ET.
           EXIT_MODE=vwap: a 5-min close back across VWAP, the stock through the hard stop (first fixed level beyond
           VWAP), 15:45 ET. Chart levels are shown in each plan as levels to watch.

Data note: on Alpaca's free plan, option trades are only available 15+ minutes after the fact, so the scanner reads
the bar that ended FLOW_LAG_MIN minutes ago (default 16). With a real-time options data plan set FLOW_LAG_MIN=0.

Phases:  auto (scheduled), replay YYYY-MM-DD (run the whole pipeline on a past day, no orders), status.
PAPER ONLY: refuses non-paper accounts (same check as orb_bot).
"""
import math, os, re, statistics, sys, time
from datetime import date, datetime, timedelta, timezone
import orb_bot as ob

ob.TAG = "flow"  # order tags and realized P&L belong to this bot
ET, get, req, log, tg, now = ob.ET, ob.get, ob.req, ob.log, ob.tg, ob.now
TRADE, DATA = ob.TRADE, ob.DATA
NAMES = [x.strip() for x in os.environ.get("FLOW_NAMES", "NVDA,TSLA,AAPL,AMD,MU,META,AMZN,MSFT,GOOGL,AVGO,PLTR,NFLX,SNDK,INTC,MRVL,HOOD,RKLB,NBIS").split(",") if x.strip()]
SECTORS = ["XLK", "XLF", "XLE", "XLV", "XLY", "XLP", "XLI", "XLB", "XLU", "XLRE", "XLC"]
LAG = int(os.environ.get("FLOW_LAG_MIN", "16"))
MAX_TRADES = int(os.environ.get("MAX_TRADES", "3"))
BIG = 10000.0
# Sell automatically at target 2? Off by default: on the Nov 2026 replay, selling at level targets cut the biggest
# winners (e.g. 11/20: +10%/+2%/+76% at targets vs +193%/+241%/+342% holding to the VWAP exit).
EXIT_AT_TARGET = os.environ.get("EXIT_AT_TARGET", "0") == "1"
# EXIT_MODE "option" (Denis, 2026-12-02): sell at +TP_PCT on the option (resting limit order placed at entry) or at
# -SL_PCT (checked every 30 s on the option's quote), else at 15:45. "vwap": 5-min close back across VWAP + level stop.
EXIT_MODE = os.environ.get("EXIT_MODE", "option")
# CONTRACT_RULE "astro" (default): nearest expiry, first out-of-the-money strike under MAX_PREMIUM (how Astro's posted contracts
# look); "flow": the contract with the most big buying in the last 15 min.
CONTRACT_RULE = os.environ.get("CONTRACT_RULE", "astro")
TP_PCT = float(os.environ.get("TP_PCT", "1.0")); SL_PCT = float(os.environ.get("SL_PCT", "0.5"))
# Swing plays (Denis, 2026-12-03; test bot/research/swing_exit_test.py on 40 later-expiry plays, Astro's and the
# bot's): a contract that expires after today is held overnight, up to SWING_DAYS trading days (never past expiry
# day), sold at +SWING_TP or -SWING_SL; once it is up +SWING_LOCK_AT the stop moves up to +SWING_LOCK. Same-day
# contracts (SPY/QQQ 0DTE, stocks on expiry day) keep TP_PCT/SL_PCT and the 15:45 close.
SWING = os.environ.get("SWING", "1") == "1"
SWING_TP, SWING_SL = float(os.environ.get("SWING_TP", "3.0")), float(os.environ.get("SWING_SL", "0.65"))
SWING_LOCK_AT, SWING_LOCK = float(os.environ.get("SWING_LOCK_AT", "1.0")), float(os.environ.get("SWING_LOCK", "0.5"))
SWING_DAYS = int(os.environ.get("SWING_DAYS", "2"))
# Contract price cap (Denis, 2026-12-04): $5, was $3. Astro's 118 posted entries: median $2.37, 31% above $3 (mostly
# QQQ/SPY/MU), 6% above $5; under a $3 cap the bot stepped further out of the money than Astro. One contract must still
# fit MIN_ONE_MULT x the per-play budget (1.5 x $300 = $450 at a $10k account).
MAX_PREMIUM = float(os.environ.get("MAX_PREMIUM", "5.0"))
# High conviction (Denis, 2026-12-03: "buy plays for next week if conviction is strong"): when the Astro-likeness score
# clears the model's top-6-a-day bar (or CONVICTION_SCORE), buy next week's expiry instead of the nearest one, and
# hold it as a swing for up to NEXT_WEEK_DAYS trading days.
NEXT_WEEK = os.environ.get("NEXT_WEEK", "1") == "1"
NEXT_WEEK_DAYS = int(os.environ.get("NEXT_WEEK_DAYS", "3"))
# Flip (Denis, 2026-12-04): a name already played today can be played once more, the other direction, once its
# first play has closed (Astro flips with the market, e.g. SPY calls in the morning, puts after the turn).
FLIP = os.environ.get("FLIP", "1") == "1"
# Re-entry (testing, 2026-12-05; off unless REENTRY=1): after a play on a name closes, the same direction can be bought
# again when fresh flow (a 15-minute window that starts after the exit) clears the bar again; Astro re-enters like
# this (Dec 4: SPY/QQQ puts stopped in the midday chop, then the afternoon leg down). Max MAX_PER_NAME plays a name a day.
REENTRY = os.environ.get("REENTRY", "0") == "1"
MAX_PER_NAME = int(os.environ.get("MAX_PER_NAME", "3"))
MAX_OPEN = int(os.environ.get("MAX_OPEN", "8"))  # all open flow positions, swings carried from earlier days included
MULTI = set("fghijlmtu") | set("knopqrs"); CANCEL = set("ACEG")
# A2 "Astro-aligned" rules (Denis, 2026-12-02; backtest BT-20261202-A2): SPY/QQQ same-day options added, flow >= 2x
# normal, Desk must lean WITH the trade, scanning from the 9:30 bar.
INDEX = [x.strip() for x in os.environ.get("FLOW_INDEX", "SPY,QQQ").split(",") if x.strip()]
ALL = NAMES + [x for x in INDEX if x not in NAMES]
K_FLOW = float(os.environ.get("FLOW_MULT", "2"))
DESK_WITH = os.environ.get("DESK_WITH", "1") == "1"
SCAN_FIRST, SCAN_LAST = int(os.environ.get("SCAN_FIRST_MIN", "570")), 835   # bars starting 9:30 .. 13:55 ET
BASE_FILE = os.environ.get("FLOWBASE_FILE", "flowbase.json")  # daily flow history, kept in the Actions cache
T_START = time.time(); RUN_LIMIT = float(os.environ.get("RUN_LIMIT_MIN", "340")) * 60  # GitHub stops jobs at 6h
OCC = re.compile(r"^([A-Z]+)(\d{6})([CP])(\d{8})$")


def is_index(n): return n in INDEX
def near(n): return 0.01 if is_index(n) else 0.02           # strikes counted in the flow (as tested)
def span(n): return 0.03 if is_index(n) else 0.05           # strikes listed around the open
def expiry(n, d, wk): return d if is_index(n) else wk         # SPY/QQQ: same-day; stocks: this week's


def ts(x):
    """Alpaca timestamp (Z or offset, up to nanoseconds) -> ET datetime."""
    return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", x.replace("Z", "+00:00"))).astimezone(ET)


def bar_start(t):  # minutes since midnight, floored to 5
    m = t.hour * 60 + t.minute
    return m - m % 5


def at(d, minute):
    return datetime(d.year, d.month, d.day, minute // 60, minute % 60, tzinfo=ET)


# ------------------------------------------------------------------ stock bars, VWAP, levels
def stock_bars(syms, d, feed, end=None):
    st = at(d, 570); en = end or at(d, 960); out = {s: [] for s in syms}
    for i in range(0, len(syms), 30):
        tok = None
        while True:
            p = dict(symbols=",".join(syms[i:i + 30]), timeframe="5Min", feed=feed, start=st.isoformat(),
                     end=en.isoformat(), limit=10000, adjustment="raw")  # raw prices match option strikes
            if tok: p["page_token"] = tok
            js = get(DATA, "/v2/stocks/bars", **p)
            for s, bl in (js.get("bars") or {}).items():
                out[s].extend(bl)
            tok = js.get("next_page_token")
            if not tok: break
    res = {}
    for s, bl in out.items():
        rows, pv, vv = {}, 0.0, 0.0
        o0 = bl[0]["o"] if bl else None
        for x in bl:
            m = bar_start(datetime.fromisoformat(x["t"].replace("Z", "+00:00")).astimezone(ET))
            if m < 570 or m > 955: continue
            pv += (x["h"] + x["l"] + x["c"]) / 3 * x["v"]; vv += x["v"]
            rows[m] = {"o": x["o"], "h": x["h"], "l": x["l"], "c": x["c"], "vwap": pv / vv if vv else x["c"],
                       "ret0": x["c"] / o0 - 1 if o0 else 0.0}
        res[s] = rows
    return res


def ema(vals, n):
    if not vals: return None
    a, e = 2 / (n + 1), vals[0]
    for v in vals[1:]: e = a * v + (1 - a) * e
    return e


def daily_levels(sym, d):
    js = get(DATA, "/v2/stocks/bars", symbols=sym, timeframe="1Day", feed="sip", adjustment="split",
             start=(d - timedelta(days=400)).isoformat(), end=at(d, 0).isoformat(), limit=1000)
    b = [x for x in (js.get("bars") or {}).get(sym) or [] if x["t"][:10] < d.isoformat()]
    if len(b) < 6: return {}
    c = [x["c"] for x in b]
    L = {"prior-day high": b[-1]["h"], "prior-day low": b[-1]["l"], "prior-day close": b[-1]["c"],
         "5-day high": max(x["h"] for x in b[-5:]), "5-day low": min(x["l"] for x in b[-5:])}
    if len(c) >= 50: L["50-day avg"] = sum(c[-50:]) / 50
    if len(c) >= 200: L["200-day avg"] = sum(c[-200:]) / 200
    return L


def week_expiry(d):
    cal = get(TRADE, "/v2/calendar", start=d.isoformat(), end=(d + timedelta(days=7)).isoformat())
    wk = [date.fromisoformat(x["date"]) for x in cal if date.fromisoformat(x["date"]).isocalendar()[:2] == d.isocalendar()[:2]]
    return max(wk) if wk else d


def contracts(sym, exp, lo, hi, d):
    """Listed contracts for one expiry in a strike range (works for expired contracts too via status=inactive)."""
    out = []
    for status in (("active",) if exp > now().date() else ("active", "inactive") if exp == now().date() else ("inactive", "active")):
        tok = None
        while True:
            p = dict(underlying_symbols=sym, expiration_date=exp.isoformat(), strike_price_gte=f"{lo:.2f}",
                     strike_price_lte=f"{hi:.2f}", limit=1000, status=status)
            if tok: p["page_token"] = tok
            js = get(TRADE, "/v2/options/contracts", **p)
            out += js.get("option_contracts") or []
            tok = js.get("next_page_token")
            if not tok: break
        if out: break
    if not out:  # expired contracts may not be listed: build the symbols the same way the backtest download did
        p = (lo + hi) / 2
        steps = [0.5, 1, 2.5] if p < 50 else [1, 2.5, 5] if p < 200 else [2.5, 5, 10] if p < 600 else [5, 10]
        ks = sorted({round(math.ceil(lo / st) * st + i * st, 2) for st in steps for i in range(int((hi - lo) / st) + 2)
                     if math.ceil(lo / st) * st + i * st <= hi})
        out = [{"symbol": f"{sym}{exp:%y%m%d}{'C' if t == 'call' else 'P'}{int(round(k * 1000)):08d}", "type": t,
                "strike_price": str(k), "open_interest": None} for t in ("call", "put") for k in ks]
    return out


def option_levels(sym, cs, price):
    """Call wall / put wall from open interest; expected move from the ATM implied volatility."""
    L = {}
    calls = [c for c in cs if c["type"] == "call" and float(c["strike_price"]) >= price and c.get("open_interest")]
    puts = [c for c in cs if c["type"] == "put" and float(c["strike_price"]) <= price and c.get("open_interest")]
    if calls: L["call wall"] = float(max(calls, key=lambda c: float(c["open_interest"]))["strike_price"])
    if puts: L["put wall"] = float(max(puts, key=lambda c: float(c["open_interest"]))["strike_price"])
    try:
        atm = min(cs, key=lambda c: abs(float(c["strike_price"]) - price))["symbol"]
        snap = (get(DATA, "/v1beta1/options/snapshots", symbols=atm, feed="indicative").get("snapshots") or {}).get(atm) or {}
        iv = snap.get("impliedVolatility")
        if iv:
            em = price * float(iv) / math.sqrt(252)
            L["expected move up"], L["expected move down"] = price + em, price - em
    except Exception as e:
        log(f"IV {sym}: {e}")
    return L


# ------------------------------------------------------------------ option trade flow
class Flow:
    """Aggregates option trades into 5-min bars per contract: big buy / big sell premium (tick test)."""
    def __init__(self):
        self.lastp, self.sign = {}, {}

    def pull(self, syms, t0, t1):
        bars = {}
        for i in range(0, len(syms), 100):
            tok = None
            while True:
                p = dict(symbols=",".join(syms[i:i + 100]), start=t0.isoformat(), end=t1.isoformat(), limit=10000, sort="asc")
                if tok: p["page_token"] = tok
                js = get(DATA, "/v1beta1/options/trades", **p)
                for s, tl in (js.get("trades") or {}).items():
                    for x in tl:
                        c = x.get("c", "")
                        if c in CANCEL: continue
                        pr, sz = float(x["p"]), int(x["s"]); prev = self.lastp.get(s)
                        sg = self.sign.get(s, 0) if prev is None or pr == prev else (1 if pr > prev else -1)
                        if prev is None or pr != prev: self.lastp[s] = pr
                        self.sign[s] = sg
                        m = bar_start(ts(x["t"]))
                        b = bars.setdefault((s, m), [0.0, 0.0])
                        if c in MULTI: continue
                        prem = pr * sz * 100
                        if prem < BIG or sg == 0: continue
                        b[0 if sg > 0 else 1] += prem
                tok = js.get("next_page_token")
                if not tok: break
        return bars


def net_flow(bars, cs, price, m, pct=0.02):
    """Bullish big-order premium near the money in bar m (calls bought + puts sold - calls sold - puts bought)."""
    net, cb, pb, seen = 0.0, 0.0, 0.0, False
    for c in cs:
        k = float(c["strike_price"])
        if abs(k / price - 1) > pct: continue
        b = bars.get((c["symbol"], m))
        if not b: continue
        seen = True
        if c["type"] == "call": net += b[0] - b[1]; cb += b[0]
        else: net += b[1] - b[0]; pb += b[0]
    return net, cb, pb, seen


_DAY = {}


def day_data(dd):
    """A past day's stock bars and, per name, (contracts, flow bars for the whole day). Cached for multi-day replays."""
    if dd not in _DAY:
        sb = stock_bars(ALL, dd, "sip"); wk = week_expiry(dd); per = {}
        for n in ALL:
            if not sb.get(n): continue
            op = sb[n][min(sb[n])]["o"]; cs = contracts(n, expiry(n, dd, wk), op * (1 - span(n)), op * (1 + span(n)), dd)
            if cs: per[n] = (cs, Flow().pull([c["symbol"] for c in cs], at(dd, 570), at(dd, SCAN_LAST + 10)))
        _DAY[dd] = (sb, per)
    return _DAY[dd]


def day_absnet(dd):
    """{name: {bar: |net big-order flow|}} for one past day (bars with any trade only, as in the backtest)."""
    sb, per = day_data(dd); out = {n: {} for n in ALL}
    for n, (cs, bars) in per.items():
        for m in range(570, SCAN_LAST + 1, 5):
            if m in sb[n]:
                net, _, _, seen = net_flow(bars, cs, sb[n][m]["c"], m, near(n))
                if seen: out[n][str(m)] = round(abs(net), 2)
    return out


def load_base():
    try:
        import json
        with open(BASE_FILE) as f: return json.load(f)
    except Exception:
        return {}


def save_base(cache):
    import json
    keep = sorted(cache)[-45:]
    with open(BASE_FILE, "w") as f: json.dump({k: cache[k] for k in keep}, f)


def baselines(d, flowlog=True):
    """Median |net flow| per name and bar over the prior 20 trading days (same rules as the backtest)."""
    cal = get(TRADE, "/v2/calendar", start=(d - timedelta(days=40)).isoformat(), end=(d - timedelta(days=1)).isoformat())
    days = [date.fromisoformat(x["date"]) for x in cal][-20:]
    hist = {n: {} for n in ALL}; t0 = time.time(); cache = load_base(); new = 0
    for dd in days:
        k = dd.isoformat()
        if not (k in cache and all(n in cache[k] for n in ALL)):
            cache[k] = day_absnet(dd); new += 1
            if flowlog: log(f"baseline day {dd} computed ({(time.time() - t0) / 60:.1f} min)")
        for n, mm in cache[k].items():
            if n in hist:
                for m, v in mm.items(): hist[n].setdefault(int(m), []).append(v)
    if new: save_base(cache)
    log(f"baselines: {len(days) - new} days from the cache, {new} computed")
    return {n: {m: statistics.median(v) for m, v in hm.items() if len(v) >= 10} for n, hm in hist.items()}


def record(days):
    """After the close: add each day's flow history to the cache so the morning start is quick."""
    cache = load_base()
    for dd in days:
        cache[dd.isoformat()] = day_absnet(dd); log(f"recorded {dd}")
        _DAY.pop(dd, None); save_base(cache)  # saved after every day, so a cut-off run keeps what it did
    save_base(cache)


# ------------------------------------------------------------------ desk
def desk_lean(sb, m):
    spy = sb.get("SPY", {}).get(m)
    if not spy: return 0, "no SPY data"
    v = (1 if spy["c"] > spy["vwap"] else -1); parts = [f"SPY {'above' if v > 0 else 'below'} VWAP"]
    r = spy["ret0"]; v += 1 if r > 0 else -1 if r < 0 else 0; parts.append(f"SPY {r * 100:+.2f}% on day")
    ups = [sb[s][m]["c"] > sb[s][m]["vwap"] for s in SECTORS if sb.get(s, {}).get(m)]
    if ups:
        sh = sum(ups) / len(ups); v += 1 if sh > 0.6 else -1 if sh < 0.4 else 0; parts.append(f"{sum(ups)}/{len(ups)} sectors above VWAP")
    vx = sb.get("VIXY", {}).get(m)
    if vx:
        v += 1 if vx["ret0"] < 0 else -1 if vx["ret0"] > 0 else 0; parts.append(f"VIXY {vx['ret0'] * 100:+.1f}%")
    return v, ", ".join(parts)


def lean_word(v):
    return "CALLS" if v >= 2 else "PUTS" if v <= -2 else "NEUTRAL"


# ------------------------------------------------------------------ plan
def build_levels(n, d, sb, m, cs, daily, pm):
    b = sb[n]; mins = sorted(k for k in b if k <= m); closes = [b[k]["c"] for k in mins]
    price = b[m]["c"]; L = dict(daily.get(n, {}))
    if pm.get(n) and pm[n][0]: L["premarket high"], L["premarket low"] = pm[n]
    orb = [b[k] for k in mins if k < 585]
    if orb: L["opening-range high"], L["opening-range low"] = max(x["h"] for x in orb), min(x["l"] for x in orb)
    L["VWAP"] = b[m]["vwap"]
    if len(closes) >= 3: L["9 EMA (5-min)"], L["20 EMA (5-min)"] = ema(closes, 9), ema(closes, 20)
    L.update(option_levels(n, cs, price))
    return {k: v for k, v in L.items() if v}


MOVING = ("VWAP", "9 EMA (5-min)", "20 EMA (5-min)")


def stop_targets(levels, price, side):
    """Stop: the first fixed level beyond VWAP (a 5-min close back across VWAP already exits the trade, so a stop
    inside VWAP would only catch noise; moving averages are not used as stops). Targets: the next two levels."""
    gap = price * 0.0015; vw = levels.get("VWAP", price)
    below = sorted(((v, k) for k, v in levels.items() if v < price - gap), reverse=True)
    above = sorted((v, k) for k, v in levels.items() if v > price + gap)
    if side == 1:
        st = [x for x in below if x[1] not in MOVING and x[0] < vw - gap]
        stop = st[0] if st else (min(price, vw) * 0.995, "0.5% below VWAP"); tg_ = above[:2]
    else:
        st = [x for x in above if x[1] not in MOVING and x[0] > vw + gap]
        stop = st[0] if st else (max(price, vw) * 1.005, "0.5% above VWAP"); tg_ = below[:2]
    while len(tg_) < 2:
        last = tg_[-1][0] if tg_ else price
        tg_.append((last + side * price * 0.005, "0.5% step, no level"))
    return stop, tg_


# ------------------------------------------------------------------ orders (paper)
def flow_contracts(fbars, cs, want, m, price):
    """Contracts of the trade's type ranked by big buying over the last 15 minutes (Astro posts the contract where the
    flow printed); within 8% of the price."""
    tot = {}
    for c in cs:
        if c["type"] != want or abs(float(c["strike_price"]) / price - 1) > 0.08: continue
        v = sum((fbars.get((c["symbol"], mm)) or [0.0, 0.0])[0] for mm in (m - 10, m - 5, m))
        if v > 0: tot[c["symbol"]] = (v, c)
    return sorted(tot.values(), key=lambda z: -z[0])  # [(premium, contract), ...]


def astro_contract(n, d, want, price, budget, replay=False, week="this", when=None):
    """Contract the way Astro's posted plays look (24 of their plays, Nov 25 - Dec 2): the nearest expiry (same day
    when one is listed), the first out-of-the-money strike whose price is <= MAX_PREMIUM ($5) and fits the size (one contract
    <= MIN_ONE_MULT x budget). Live prices from quotes; replays (no quote history) use the last trade in the 20 min
    before `when` plus 2% as the ask, so they buy what the live bot could afford (fixed 2026-12-05: replays used to take
    the first out-of-the-money strike at any price, e.g. $7-11 next-week SPY/QQQ puts the live bot can't buy)."""
    out = {}
    lo, hi = (d, d + timedelta(days=7)) if week == "this" else (d + timedelta(days=7 - d.weekday()), d + timedelta(days=13 - d.weekday()))
    for status in (("active",) if not replay else ("inactive", "active")):
        tok = None
        while True:
            p = dict(underlying_symbols=n, expiration_date_gte=lo.isoformat(), expiration_date_lte=hi.isoformat(),
                     strike_price_gte=f"{price * 0.9:.2f}", strike_price_lte=f"{price * 1.1:.2f}", type=want, limit=1000, status=status)
            if tok: p["page_token"] = tok
            js = get(TRADE, "/v2/options/contracts", **p)
            for c in js.get("option_contracts") or []: out[c["symbol"]] = c
            tok = js.get("next_page_token")
            if not tok: break
    if not out: return None, ""
    label = "nearest expiry" if week == "this" else "next week's expiry"
    exps = sorted({c["expiration_date"] for c in out.values()}, reverse=(week != "this"))  # next week: its Friday first
    for exp in exps[:2]:
        otm = sorted((c for c in out.values() if c["expiration_date"] == exp and
                      (float(c["strike_price"]) >= price if want == "call" else float(c["strike_price"]) <= price)),
                     key=lambda c: abs(float(c["strike_price"]) - price))
        if replay:
            if not otm: continue
            if when is None: return otm[0], f"{label}, first out-of-the-money strike"  # legacy A2 replays
            cand = otm[:8]
            js = get(DATA, "/v1beta1/options/bars", symbols=",".join(c["symbol"] for c in cand), timeframe="1Min",
                     start=(when - timedelta(minutes=20)).isoformat(), end=when.isoformat(), limit=10000)
            last = {k: v[-1]["c"] for k, v in (js.get("bars") or {}).items() if v}
            for c in cand:
                px = last.get(c["symbol"])
                if px and px * 1.02 <= MAX_PREMIUM and px * 102 <= ob.MIN_ONE_MULT * budget:
                    return c, f"{label}, first out-of-the-money strike under ${MAX_PREMIUM:g} (~${px * 1.02:.2f}, last trade + 2%)"
            continue
        for c in otm[:8]:
            bid, ask = ob.option_quote(c["symbol"])
            if 0 < ask <= MAX_PREMIUM and ask * 100 <= ob.MIN_ONE_MULT * budget:
                return c, f"{label}, first out-of-the-money strike under ${MAX_PREMIUM:g} (${ask:.2f})"
    return None, ""


def affordable(cs, want, price, budget):
    """At-the-money first; if one contract costs more than MIN_ONE_MULT x budget, try up to 2 strikes further out."""
    same = [c for c in cs if c["type"] == want]
    atm = min(same, key=lambda c: abs(float(c["strike_price"]) - price))
    k0 = float(atm["strike_price"])
    out = sorted([c for c in same if (float(c["strike_price"]) > k0 if want == "call" else float(c["strike_price"]) < k0)],
                 key=lambda c: abs(float(c["strike_price"]) - k0))[:2]
    last = ""
    for c in [atm] + out:
        bid, ask = ob.option_quote(c["symbol"])
        if ask <= 0: last = "no quote"; continue
        if ask * 100 <= ob.MIN_ONE_MULT * budget: return c, ""
        last = f"one contract ${ask * 100:,.0f} vs ${budget:,.0f} budget"
    return None, last

def hold_until(d, exp, hold=None):
    """Last day to hold: today for same-day contracts; else `hold` (SWING_DAYS) trading days on, never past expiry day."""
    if not SWING or exp <= d: return d
    days = [date.fromisoformat(x["date"]) for x in get(TRADE, "/v2/calendar", start=d.isoformat(), end=exp.isoformat())]
    days = [x for x in days if x >= d] or [d]
    return days[min(SWING_DAYS if hold is None else hold, len(days) - 1)]


def exits_for(t):
    """Fill in a trade's exit rule from its hold date: tp, sl, swing."""
    sw = t.get("until") is not None and t["until"] > t.get("day", t["until"])
    t.update(swing=sw, tp=SWING_TP if sw else TP_PCT, sl=SWING_SL if sw else SL_PCT)
    t.setdefault("locked", False)
    return t


def exit_text(t):
    if t["swing"]:
        return (f"swing (expires {OCC.match(t['occ']).group(2)[2:4]}/{OCC.match(t['occ']).group(2)[4:]}): sell at "
                f"+{t['tp']:.0%} (limit order) or -{t['sl']:.0%}; once up +{SWING_LOCK_AT:.0%} the stop moves to "
                f"+{SWING_LOCK:.0%}; else sell {t['until']:%a %m/%d} 15:45")
    return f"option +{t['tp']:.0%} (limit order) or -{t['sl']:.0%}, else 15:45"


def buy(occ, budget, stop, t2, until=None):
    bid, ask = ob.option_quote(occ)
    if ask <= 0: return None, "no quote"
    qty = math.floor(budget / (ask * 100)) or (1 if ask * 100 <= ob.MIN_ONE_MULT * budget else 0)
    if qty == 0: return None, f"one contract ${ask * 100:.0f} > budget ${budget:.0f}"
    cap = ask * 1.10 + 0.05
    for k in range(3):
        bid, ask = ob.option_quote(occ); lim = round(min(cap, ask + 0.02), 2)
        o = req("POST", TRADE + "/v2/orders", {"symbol": occ, "qty": str(qty), "side": "buy", "type": "limit",
                                               "limit_price": f"{lim:.2f}", "time_in_force": "day",
                                               "client_order_id": f"flow-{occ}-s{stop:.2f}-t{t2:.2f}"
                                                                  + (f"-u{until:%y%m%d}" if until else "") + f"-{int(time.time())}"})
        o = ob.wait_fill(o["id"], 15)
        if o["status"] == "filled": return o, ""
        try: req("DELETE", TRADE + f"/v2/orders/{o['id']}")
        except Exception: pass
        time.sleep(2); o = get(TRADE, f"/v2/orders/{o['id']}")
        if float(o.get("filled_qty") or 0) > 0: return o, ""  # partly filled: keep what we got, don't buy again
    return None, "not filled after 3 tries"


def sell(occ, qty, why):
    o = req("POST", TRADE + "/v2/orders", {"symbol": occ, "qty": str(qty), "side": "sell", "type": "market",
                                           "time_in_force": "day", "client_order_id": f"flow-x-{re.sub('[^A-Za-z0-9]', '', why)[:12]}-{int(time.time())}"})
    return ob.wait_fill(o["id"], 60)


def entries_since(t0):
    """Filled flow-bot buys since t0: [{name, side, occ, stop, t2, qty, fill, m, day, until, tp, sl, swing}]."""
    out = []
    for o in get(TRADE, "/v2/orders", status="all", after=t0.isoformat(), limit=500, direction="asc"):
        cid = o.get("client_order_id") or ""
        if not cid.startswith("flow-") or cid.startswith("flow-x-") or o["side"] != "buy" or not float(o.get("filled_qty") or 0):
            continue
        parts = cid.split("-"); mt = OCC.match(o["symbol"])
        try:
            stop = float(next(x[1:] for x in parts if x.startswith("s"))); t2 = float(next(x[1:] for x in parts if x.startswith("t")))
        except StopIteration:
            continue
        ft = ts(o.get("filled_at") or o.get("updated_at") or o["submitted_at"])
        u = next((x[1:] for x in parts if x.startswith("u") and len(x) == 7 and x[1:].isdigit()), None)
        until = datetime.strptime(u, "%y%m%d").date() if u else ft.date()
        out.append(exits_for({"name": mt.group(1), "side": 1 if mt.group(3) == "C" else -1, "occ": o["symbol"], "stop": stop,
                              "t2": t2, "qty": int(float(o["filled_qty"])), "fill": float(o["filled_avg_price"]),
                              "m": bar_start(ft), "day": ft.date(), "until": until}))
    return out


def today_entries(d):
    """Today's filled flow-bot buys (lets any run pick up the day)."""
    return [e for e in entries_since(at(d, 540)) if e["day"] == d]


def open_entries(d):
    """Every flow position still held: today's and swings carried from earlier days. need_target: no resting sell."""
    held = {p["symbol"]: int(float(p["qty"])) for p in ob.option_positions()}
    if not held: return []
    latest = {}
    for e in entries_since(at(d - timedelta(days=14), 540)):
        if held.get(e["occ"], 0) > 0: latest[e["occ"]] = e
    out = []
    for occ, e in latest.items():
        sells = [o for o in get(TRADE, "/v2/orders", status="open", symbols=occ, limit=50) if o["side"] == "sell"]
        e = dict(e, qty=held[occ], need_target=not sells)
        if e["day"] < d and e["swing"]: e["locked"] = swing_locked(e, d)
        out.append(e)
    return out


def swing_locked(t, d):
    """Has a carried swing already been up +SWING_LOCK_AT since entry? (then its stop sits at +SWING_LOCK)"""
    try:
        js = get(DATA, "/v1beta1/options/bars", symbols=t["occ"], timeframe="5Min",
                 start=at(t["day"], t["m"]).isoformat(), end=min(now() - timedelta(minutes=16), at(d, 960)).isoformat(), limit=10000)
        hi = max((x["h"] for x in (js.get("bars") or {}).get(t["occ"], [])
                  if 570 <= bar_start(ts(x["t"])) < 960), default=0)  # regular hours only
        return hi >= t["fill"] * (1 + SWING_LOCK_AT)
    except Exception as e:
        log(f"lock check {t['occ']}: {e}"); return False


def hand_off():
    """Start the next run before this one stops (GitHub's own schedule can run hours late). The new run waits in
    the workflow's queue and takes over as soon as this one exits."""
    tok, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not tok or not repo:
        log("no GitHub token: relying on the scheduled runs to take over"); return
    import json, urllib.request
    try:
        r = urllib.request.Request(f"https://api.github.com/repos/{repo}/actions/workflows/flow-bot.yml/dispatches",
                                   data=json.dumps({"ref": "main", "inputs": {"phase": "auto", "day": ""}}).encode(),
                                   method="POST", headers={"Authorization": f"Bearer {tok}",
                                                           "Accept": "application/vnd.github+json"})
        urllib.request.urlopen(r, timeout=30); log("queued the next run to take over")
    except Exception as e:
        tg(f"Flow bot: could not queue the afternoon run ({e}); open positions rely on the scheduled backup runs")


def out_of_time():
    return time.time() - T_START > RUN_LIMIT


# ------------------------------------------------------------------ main loop
def run(d, replay=False):
    a = ob.account() if not replay else {"equity": "10000", "last_equity": "10000"}
    equity = ob.sizing_equity(float(a["equity"])) if not replay else 10000.0
    log(f"flow bot {'REPLAY ' if replay else ''}{d}: names {','.join(ALL)}, lag {LAG} min, equity ${equity:,.0f}")
    if not replay:
        tg(f"Flow bot on (paper): watching {', '.join(ALL)}. Big-order surges ({K_FLOW:g}x normal) in this week's options "
           f"(same-day for {'/'.join(INDEX)}), checked against VWAP, the market and the Desk{' (must agree)' if DESK_WITH else ''}; "
           f"max {MAX_TRADES} plays, {ob.RISK:.0%} of ${equity:,.0f} each. "
           f"Free data: flow is read {LAG} min late, first read about {at(d, SCAN_FIRST + 5 + LAG):%H:%M} ET.")
    base = baselines(d)
    log("baselines ready: " + ", ".join(f"{n}:{len(v)}" for n, v in base.items()))
    exp = week_expiry(d); daily = {n: daily_levels(n, d) for n in ALL}
    pm = {}  # premarket high/low, fetched when a play is planned (the premarket is over by then)
    flow, fbars, cs_cache, warmed = Flow(), {}, {}, set()
    trades, open_t, last_lean, done_names = [], [], None, set()
    if not replay:  # pick up anything an earlier run did today
        trades = today_entries(d); open_t = open_entries(d); done_names = {t["name"] for t in trades}
        if trades: log(f"earlier today: {len(trades)} plays, {len(open_t)} still open")
    last_m = SCAN_LAST if replay else None
    m = SCAN_FIRST
    while m <= SCAN_LAST:
        if not replay:
            if out_of_time():
                log("run time limit: handing off to the next run"); hand_off(); return
            ready = at(d, m + 5) + timedelta(minutes=LAG, seconds=20)
            if now() < ready: wait(ready, open_t, d)
            elif now() > ready + timedelta(minutes=10):  # started late: skip bars that are too old to act on
                m += 5; continue
        mn = min(955, 5 * ((m + 5 + LAG) // 5) - 5)  # last complete stock bar when flow bar m becomes visible
        feed = "sip" if replay or LAG == 0 else "iex"  # free plan: real-time stock data is IEX only
        sb = stock_bars(list(dict.fromkeys(ALL + ["SPY", "QQQ"] + SECTORS + ["VIXY"])), d, feed, end=at(d, mn + 5))
        lean, why = desk_lean(sb, mn); w = lean_word(lean)
        if w != last_lean:
            tg(f"DESK {at(d, mn + 5):%H:%M}: leaning {w} ({lean:+d}/4) - {why}"); last_lean = w
        cands = []
        for n in ALL:
            mk_sym = ("QQQ" if n == "SPY" else "SPY") if is_index(n) else "SPY"  # the "market" check
            if ((not replay and (n in done_names or len(trades) >= MAX_TRADES)) or m not in sb.get(n, {}) or mn not in sb.get(n, {})
                    or mn not in sb.get("SPY", {}) or mn not in sb.get(mk_sym, {}) or m not in base.get(n, {})): continue
            if replay:
                if n not in day_data(d)[1]: continue
                cs_cache[n], fb = day_data(d)[1][n]; fbars.update(fb)
            else:
                if n not in cs_cache:
                    op = sb[n][min(sb[n])]["o"]; cs_cache[n] = contracts(n, expiry(n, d, exp), op * (1 - span(n)), op * (1 + span(n)), d)
                if not cs_cache[n]: continue
                fb = flow.pull([c["symbol"] for c in cs_cache[n]], at(d, m if n in warmed else 570), at(d, m + 5))
                fbars.update(fb); warmed.add(n)  # first pull starts at the open so the tick test has history
            cs = cs_cache[n]
            net, cb, pb, _ = net_flow(fbars, cs, sb[n][m]["c"], m, near(n)); b0 = base[n][m]
            if b0 <= 0: continue
            if replay:  # every name and bar, for comparing with other signal sources (e.g. Astro's posts)
                s_, mk_ = sb[n][mn], sb[mk_sym][mn]
                log(f"SIG {d} {m} {mn} {n} {net / b0:+.2f} {cb:.0f} {pb:.0f} {1 if s_['c'] > s_['vwap'] else -1:+d} "
                    f"{1 if mk_['c'] > mk_['vwap'] else -1:+d} {(s_['ret0'] if is_index(n) else s_['ret0'] - sb['SPY'][mn]['ret0']):+.5f} {lean:+d}")
            side = 1 if (net >= K_FLOW * b0 and cb >= 2 * pb) else -1 if (net <= -K_FLOW * b0 and pb >= 2 * cb) else 0
            if not side: continue
            s, mk = sb[n][mn], sb[mk_sym][mn]
            rs = s["ret0"] if is_index(n) else s["ret0"] - sb["SPY"][mn]["ret0"]
            ok = ((s["c"] > s["vwap"]) == (side == 1) and (mk["c"] > mk["vwap"]) == (side == 1)
                  and side * rs > 0 and side * lean >= (2 if DESK_WITH else 0))
            log(f"flow bar {at(d, m):%H:%M} (seen {at(d, mn + 5):%H:%M}) {n} surge {'CALL' if side > 0 else 'PUT'} {abs(net) / b0:.1f}x normal -> gate {'PASS' if ok else 'fail'}")
            if ok and n not in done_names and len(trades) < MAX_TRADES: cands.append((abs(net) / b0, n, side, net, cb, pb, mk_sym, rs))
        for strength, n, side, net, cb, pb, mk_sym, rs in sorted(cands, reverse=True):
            if len(trades) >= MAX_TRADES: break
            s = sb[n][mn]; price = s["c"]; xp_n = expiry(n, d, exp)
            if not replay and n not in pm: pm[n] = ob.premarket_levels(n, d)
            levels = build_levels(n, d, sb, mn, cs_cache[n], daily, pm)
            (stop, sname), tgts = stop_targets(levels, price, side)
            want = "call" if side == 1 else "put"
            cs_play = cs_cache[n]
            if abs(price / sb[n][min(sb[n])]["o"] - 1) > 0.03:  # big move since the open: list strikes around the price now
                cs_play = contracts(n, xp_n, price * 0.97, price * 1.03, d) or cs_play
            atm = min((c for c in cs_play if c["type"] == want), key=lambda c: abs(float(c["strike_price"]) - price))
            fl = flow_contracts(fbars, cs_cache[n], want, m, price); con, why_c, budget = None, "", ob.RISK * equity
            if not replay and ob.daily_loss_hit(equity)[0]:
                tg(f"Skipped {n}: daily loss limit reached"); continue
            if CONTRACT_RULE == "astro":
                con, why_c = astro_contract(n, d, want, price, budget, replay)
                if con: xp_n = date.fromisoformat(con["expiration_date"])
            if con is not None:
                pass
            elif replay:
                con = fl[0][1] if fl else atm
                why_c = f"the contract with the most big buying (${fl[0][0] / 1000:,.0f}k in 15 min)" if fl else "at the money"
            else:
                for v, c in fl[:4]:
                    bid, ask = ob.option_quote(c["symbol"])
                    if 0 < ask * 100 <= ob.MIN_ONE_MULT * budget:
                        con, why_c = c, f"the contract with the most big buying that fits the size (${v / 1000:,.0f}k in 15 min)"; break
                if con is None:
                    con, err = affordable(cs_play, want, price, budget)
                    if not con:
                        tg(f"Skipped {n} {'CALL' if side > 0 else 'PUT'}: too expensive at this size ({err})"); done_names.add(n); continue
                    why_c = "at the money" if con["symbol"] == atm["symbol"] else "nearest affordable strike"
            ex_txt = (f"exits: option +{TP_PCT:.0%} (limit order) or -{SL_PCT:.0%}, else 15:45" if EXIT_MODE == "option" else
                      f"exit: 5-min close back {'below' if side > 0 else 'above'} VWAP {levels['VWAP']:.2f}, "
                      f"hard stop {stop:.2f} ({sname})")
            plan = (f"PLAY {n} {'CALL' if side > 0 else 'PUT'} {float(con['strike_price']):g} exp {xp_n:%m/%d}"
                    f"{' (0DTE)' if xp_n == d else ''} ({con['symbol']}) - {why_c}\n"
                    f"Stock {price:.2f} | {'support' if side > 0 else 'resistance'} {stop:.2f} ({sname}) | "
                    f"{'resistance' if side > 0 else 'support'} ahead {tgts[0][0]:.2f} ({tgts[0][1]}), {tgts[1][0]:.2f} ({tgts[1][1]})\n"
                    f"{ex_txt}\n"
                    f"Why: big-order {'call buying' if side > 0 else 'put buying'} {strength:.1f}x normal "
                    f"(net ${abs(net) / 1000:,.0f}k), {'above' if side > 0 else 'below'} VWAP, {mk_sym} agrees, "
                    f"{rs * 100:+.2f}% {'on the day' if is_index(n) else 'vs SPY'}, Desk {w} ({lean:+d})"
                    + (f"\nFlow read is {LAG} min delayed (free data)" if LAG else ""))
            entry = {"name": n, "side": side, "occ": con["symbol"], "stop": stop, "t2": tgts[1][0], "m": mn, "plan": plan}
            if replay:
                tg("[replay] " + plan); trades.append(entry); done_names.add(n); continue
            o, err = buy(entry["occ"], ob.RISK * equity, stop, tgts[1][0])
            if not o:
                tg(f"Skipped {n}: {err}\n{plan}"); continue
            entry.update(qty=int(float(o["filled_qty"])), fill=float(o["filled_avg_price"]))
            if EXIT_MODE == "option": place_target(entry)
            tg(f"ENTRY {entry['qty']}x @ ${entry['fill']:.2f}\n{plan}")
            trades.append(entry); open_t.append(entry); done_names.add(n)
        if not replay and open_t: manage(open_t, d, mn)
        m += 5
    if replay:
        tot, res = 0.0, []
        for t in trades:
            r = replay_outcome(d, t)
            if not r: log(f"[replay] {t['name']}: no option bars to score"); continue
            ret, why, tx, e, xp = r; usd = ob.RISK * 10000 * ret; tot += usd
            r1 = replay_outcome(d, t, mode="vwap" if EXIT_MODE == "option" else "option")
            res.append((d, t["name"], "CALL" if t["side"] > 0 else "PUT", f"{at(d, t['m'] + 5):%H:%M}", tx, why, e, xp, ret,
                        r1[0] if r1 else ret))
            tg(f"[replay] {t['name']} exit {tx} ({why}): option ${e:.2f} -> ${xp:.2f}, {ret:+.0%} after costs = {usd:+,.0f} on a $10k account")
        tg(f"[replay {d}] {len(trades)} plays, total {tot:+,.0f} ({tot / 100:+.2f}% of $10k)"); return res
    tg(f"Flow bot scan done for today: {len(trades)} plays, {len(open_t)} still open (managed until 15:45)")
    finish(open_t, d, len(trades))


# ------------------------------------------------------------------ Astro model (SIGNAL_MODE=model)
# A logistic model of "looks like an Astro post" for each name, side and 5-min bar, trained on 112 of Astro's posted
# plays over 10 days (research repo: astro_learn2.py / astro_export.py; leave-one-day-out it caught 29% of their
# posts at ~30 alerts a day, AUC 0.84). Inputs are the option tape across ALL of a name's contracts (stocks: expiring
# within 16 days, strikes within 10%; SPY/QQQ: within 2 days, 2%) plus the stock's chart.
SIGNAL_MODE = os.environ.get("SIGNAL_MODE", "model")
MODEL_NAMES = [x.strip() for x in os.environ.get("MODEL_NAMES", "").split(",") if x.strip()] or \
    list(dict.fromkeys(ALL + ["MSTR", "LITE", "DELL", "ORCL", "ANT"]))
ISO = set("Sbd")
PACE_N, PACE_MIN = int(os.environ.get("PACE_N", "2")), int(os.environ.get("PACE_MIN", "30"))
# Shadow model (log only, never trades): "looks like an Astro Magnitude play" (Dec 2026 engine), same 15 inputs.
SHADOW_MAG = os.environ.get("SHADOW_MAG", "1") == "1"
SHADOW_TH = float(os.environ.get("SHADOW_TH", "0.5"))
# Chop filter (Astro's rule): no new plays while the market flips direction 2+ times in 30 min. Off unless CHOP_SKIP set.
# flow = sign of the session's cumulative SPY+QQQ net option premium (calls bought-sold minus puts bought-sold);
# price = SPY above/below its open.
CHOP_SKIP = os.environ.get("CHOP_SKIP", "0")   # "0" off, "flow", "price"
CHOP_FLIPS = int(os.environ.get("CHOP_FLIPS", "2"))


def load_mag():
    import json
    f = os.path.join(os.path.dirname(os.path.abspath(__file__)), "astro_model_mag.json")
    return json.load(open(f)) if SHADOW_MAG and os.path.exists(f) else None


def load_model():
    import json
    m = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "astro_model.json")))
    m["th"] = float(os.environ.get("MODEL_THRESHOLD") or m["thresholds"][os.environ.get("MODEL_ALERTS", "12")])
    m["conv"] = float(os.environ.get("CONVICTION_SCORE") or m["thresholds"]["6"])  # top ~6 a day
    return m


class Tape:
    """Per contract per 5-min bar: [buy premium, sell premium, big (>= $10k) buy premium, ISO buy premium], tick test,
    multi-leg / stock-tied prints left out, cancels dropped: the same tape the model was trained on."""
    def __init__(self): self.lastp, self.sign, self.bars = {}, {}, {}

    def pull(self, syms, t0, t1):
        for i in range(0, len(syms), 100):
            tok = None
            while True:
                p = dict(symbols=",".join(syms[i:i + 100]), start=t0.isoformat(), end=t1.isoformat(), limit=10000, sort="asc")
                if tok: p["page_token"] = tok
                js = get(DATA, "/v1beta1/options/trades", **p)
                for sy, tl in (js.get("trades") or {}).items():
                    for x in tl:
                        c = x.get("c", "")
                        if c in CANCEL: continue
                        pr, sz = float(x["p"]), int(x["s"]); prev = self.lastp.get(sy)
                        sg = self.sign.get(sy, 0) if prev is None or pr == prev else (1 if pr > prev else -1)
                        if prev is None or pr != prev: self.lastp[sy] = pr
                        self.sign[sy] = sg
                        if c in MULTI or sg == 0: continue
                        prem = pr * sz * 100; b = self.bars.setdefault((sy, bar_start(ts(x["t"]))), [0.0, 0.0, 0.0, 0.0])
                        if sg > 0:
                            b[0] += prem
                            if prem >= BIG: b[2] += prem
                            if c in ISO: b[3] += prem
                        else:
                            b[1] += prem
                tok = js.get("next_page_token")
                if not tok: break


def chain(n, d, price, replay):
    pct, days = (0.02, 2) if is_index(n) else (0.10, 16); out = {}
    for status in (("inactive", "active") if replay else ("active",)):
        tok = None
        while True:
            p = dict(underlying_symbols=n, expiration_date_gte=d.isoformat(), expiration_date_lte=(d + timedelta(days=days)).isoformat(),
                     strike_price_gte=f"{price * (1 - pct):.2f}", strike_price_lte=f"{price * (1 + pct):.2f}", limit=1000, status=status)
            if tok: p["page_token"] = tok
            js = get(TRADE, "/v2/options/contracts", **p)
            for c in js.get("option_contracts") or []: out[c["symbol"]] = 1 if c["type"] == "call" else -1
            tok = js.get("next_page_token")
            if not tok: break
    return out


def model_features(n, side, m, tape, ch, sb, hist):
    """The model's inputs for name n, side (+1 calls / -1 puts), flow bar m (same definitions as training)."""
    def flow(sd):
        tot = [0.0, 0.0, 0.0, 0.0]
        for sy, s_ in ch.items():
            if s_ != sd: continue
            for mm in (m - 10, m - 5, m):
                b = tape.bars.get((sy, mm))
                if b:
                    for i in range(4): tot[i] += b[i]
        return tot
    mine, oth = flow(side), flow(-side)
    b = sb[n]; spy = sb.get("SPY", {})
    if m not in b: return None
    c = b[m]["c"]; earlier = [k for k in b if k < m]
    orr = [b[k] for k in (570, 575, 580) if k in b and k <= m]
    orh, orl = max(x["h"] for x in orr), min(x["l"] for x in orr)
    clip = lambda v: max(-0.05, min(0.05, v)) * 100
    mom = lambda k: clip(side * (c / b[m - k]["c"] - 1)) if (m - k) in b else 0.0
    l_buy = math.log1p(mine[0]); h = hist.setdefault(n, [])
    rel = l_buy - (statistics.median(h) if h else l_buy)
    spy_c = spy.get(m, {}).get("c"); spy_c15 = spy.get(m - 15, {}).get("c"); spy_r = spy.get(m, {}).get("ret0", 0.0)
    f = {"l_buy": l_buy, "l_buy_rel": rel, "l_dom": math.log(max(1e-3, min(1e3, mine[0] / (oth[0] + 1e4)))),
         "l_iso": math.log1p(mine[3]), "l_big": math.log1p(mine[2]), "mom15": mom(15), "mom30": mom(30),
         "newext": float(bool(earlier) and ((b[m]["h"] > max(b[k]["h"] for k in earlier)) if side > 0 else (b[m]["l"] < min(b[k]["l"] for k in earlier)))),
         "or_break": float((c > orh) if side > 0 else (c < orl)), "vwap_ok": float((c > b[m]["vwap"]) == (side > 0)),
         "rs": clip(side * (b[m]["ret0"] - (0.0 if is_index(n) else spy_r))),
         "spy_mom15": clip(side * (spy_c / spy_c15 - 1)) if spy_c and spy_c15 else 0.0,
         "mkt_dir": clip(side * spy_r), "is_index": float(is_index(n)), "tod": (m - 570) / 60}
    f["_buy"], f["_oth"] = mine[0], oth[0]
    return f


def model_score(M, f):
    z = M["intercept"] + sum(w * (f[k] - mu) / sd for k, w, mu, sd in zip(M["features"], M["coef"], M["mean"], M["std"]))
    return 1 / (1 + math.exp(-z))


def run_model(d, replay=False):
    M = load_model(); names = MODEL_NAMES
    MAG = load_mag(); shadow_done = set()
    a = ob.account() if not replay else {"equity": "10000"}
    equity = ob.sizing_equity(float(a["equity"])) if not replay else 10000.0
    log(f"flow bot (Astro model) {'REPLAY ' if replay else ''}{d}: {len(names)} names, threshold {M['th']:.3f}, lag {LAG} min")
    if not replay:
        tg(f"Flow bot on (paper, Astro model): watching {', '.join(names)}. Plays when the option tape looks like Astro's "
           f"posts (score >= {M['th']:.2f}); max {MAX_TRADES} plays, {ob.RISK:.0%} of ${equity:,.0f} each. "
           f"Free data: flow read {LAG} min late, first read about {at(d, SCAN_FIRST + 5 + LAG):%H:%M} ET."
           + (f" Same-day contracts: +{TP_PCT:.0%} / -{SL_PCT:.0%}, out by 15:45. Later expiries are swings: +{SWING_TP:.0%} / "
              f"-{SWING_SL:.0%}, stop up to +{SWING_LOCK:.0%} once up +{SWING_LOCK_AT:.0%}, held up to {SWING_DAYS} days; "
              f"max {MAX_OPEN} open at once." if SWING else "")
           + (f" High conviction (score >= {M['conv']:.3f}): next week's expiry, held up to {NEXT_WEEK_DAYS} days."
              if SWING and NEXT_WEEK else ""))
    tape, chains, hist = Tape(), {}, {}
    trades, open_t, skipped, last_lean = [], [], set(), None
    chop_sig, chop_cum, chop_seen = [], 0.0, set()

    def is_open(t, mn):  # live: still held; replay: its exit comes after this bar is seen
        return t in open_t if not replay else t["exit_at"] > at(d, mn + 5)

    def exit_time(t):
        if "exit_at" not in t:  # live, after a restart: when its sell filled
            sold = [o for o in get(TRADE, "/v2/orders", status="closed", symbols=t["occ"], limit=20)
                    if o["side"] == "sell" and float(o.get("filled_qty") or 0) > 0 and o.get("filled_at")]
            t["exit_at"] = max((ts(o["filled_at"]) for o in sold), default=now())
        return t["exit_at"]

    def allowed(n, side, mn):
        """One play per name a day, plus one flip (the other direction once the first play has closed); with REENTRY,
        also the same direction again on fresh flow after the last play closed, up to MAX_PER_NAME a day."""
        if (n, side) in skipped: return False
        if any(t["name"] == n and is_open(t, mn) for t in (open_t if not replay else trades)): return False
        prev = [t for t in trades if t["name"] == n]
        if not prev: return True
        if not REENTRY: return FLIP and len(prev) == 1 and prev[0]["side"] != side
        if len(prev) >= MAX_PER_NAME: return False
        if prev[-1]["side"] != side: return FLIP
        return at(d, m - 10) >= exit_time(prev[-1])  # the signal's 15-min flow window starts after the exit

    if not replay:
        trades = today_entries(d); open_t = open_entries(d)
        for t in trades:  # same objects in both lists, so is_open works after a restart
            for o in open_t:
                if o["occ"] == t["occ"] and o["day"] == d: open_t[open_t.index(o)] = t; t.update(qty=o["qty"], need_target=o["need_target"])
        carried = [t for t in open_t if t["day"] < d]
        if carried:
            tg("Swing plays carried from earlier days: " + "; ".join(
                f"{t['name']} {OCC.match(t['occ']).group(3)} {t['occ']} paid ${t['fill']:.2f}, sell by {t['until']:%a %m/%d}"
                + (" (past its hold date: selling at 9:35)" if t["until"] < d else
                   f" (+{t['tp']:.0%} limit placed at 9:35, stop {'+' + format(SWING_LOCK, '.0%') if t['locked'] else '-' + format(t['sl'], '.0%')})")
                for t in carried))
    m = SCAN_FIRST
    while m <= SCAN_LAST:
        if not replay:
            if out_of_time():
                log("run time limit: handing off to the next run"); hand_off(); return
            ready = at(d, m + 5) + timedelta(minutes=LAG, seconds=20)
            if now() < ready: wait(ready, open_t, d)
            elif now() > ready + timedelta(minutes=10):
                m += 5; continue
        mn = min(955, 5 * ((m + 5 + LAG) // 5) - 5)
        feed = "sip" if replay or LAG == 0 else "iex"
        sb = stock_bars(list(dict.fromkeys(names + ["SPY", "QQQ"] + SECTORS + ["VIXY"])), d, feed, end=at(d, mn + 5))
        if not chains:  # first bar: every contract the model reads, around the opening price
            for n in names:
                if sb.get(n): chains[n] = chain(n, d, sb[n][min(sb[n])]["o"], replay)
            allsyms = [sy for ch in chains.values() for sy in ch]
            log(f"tape: {len(allsyms)} contracts across {len(chains)} names")
            if replay: tape.pull(allsyms, at(d, 570), at(d, SCAN_LAST + 10))
        if not replay: tape.pull(allsyms, at(d, 570 if m == SCAN_FIRST or not tape.bars else m), at(d, m + 5))
        lean, why = desk_lean(sb, mn) if mn in sb.get("SPY", {}) else (0, "")
        w = lean_word(lean)
        if w != last_lean and why:
            tg(f"{'[replay] ' if replay else ''}DESK {at(d, mn + 5):%H:%M}: leaning {w} ({lean:+d}/4) - {why}"); last_lean = w
        cands = []; shadow_c = []
        for n, ch in chains.items():
            if m not in sb.get(n, {}): continue
            fs = {}
            for side in (1, -1):
                f = model_features(n, side, m, tape, ch, sb, hist)
                if f is None: continue
                fs[side] = f; sc = model_score(M, f)
                if replay: log(f"MS {d} {m} {n} {side:+d} {sc:.4f} " + " ".join(f"{k}={f[k]:.3f}" for k in M["features"]))
                if sc >= M["th"] and allowed(n, side, mn) and mn in sb.get(n, {}): cands.append((sc, n, side, f))
                if MAG and 575 <= m <= 900 and n not in shadow_done and mn in sb.get(n, {}):
                    smag = model_score(MAG, f)
                    if smag >= SHADOW_TH: shadow_c.append((smag, n, side))
            for f in fs.values(): hist[n].append(f["l_buy"])  # history for 'vs its own day' (both sides)
        if CHOP_SKIP != "0":
            if m not in chop_seen:
                chop_seen.add(m)
                if CHOP_SKIP == "flow":
                    for ix in ("SPY", "QQQ"):
                        for sy, s_ in chains.get(ix, {}).items():
                            b = tape.bars.get((sy, m))
                            if b: chop_cum += s_ * (b[0] - b[1])
                    chop_sig.append(1 if chop_cum > 0 else -1 if chop_cum < 0 else 0)
                else:
                    r = sb.get("SPY", {}).get(m, {}); o = sb.get("SPY", {}).get(min(sb.get("SPY", {}) or [m]), {})
                    chop_sig.append(1 if r.get("c", 0) > o.get("o", 0) else -1)
            w7 = [x for x in chop_sig[-7:] if x]
            flips = sum(1 for a_, b_ in zip(w7, w7[1:]) if a_ != b_)
            if flips >= CHOP_FLIPS and cands:
                log(f"CHOP {d} {at(d, mn + 5):%H:%M}: market {CHOP_SKIP} flipped {flips}x in 30 min - skipping {len(cands)} candidate(s)")
                cands = []
        recent = [t for t in trades if t["m"] > mn - PACE_MIN]
        for sc, n, side, f in sorted(cands, key=lambda z: -z[0]):
            if len(trades) >= MAX_TRADES or len(recent) >= PACE_N: break
            if not replay and len(open_t) >= MAX_OPEN:
                log(f"{len(open_t)} positions open (max {MAX_OPEN}): no new plays this bar"); break
            if not allowed(n, side, mn): continue
            flip = any(t["name"] == n for t in trades) and [t for t in trades if t["name"] == n][-1]["side"] != side
            again = any(t["name"] == n for t in trades) and not flip
            price = sb[n][mn]["c"]; want = "call" if side > 0 else "put"; budget = ob.RISK * equity
            if not replay and ob.daily_loss_hit(equity)[0]:
                tg(f"Skipped {n}: daily loss limit reached"); break
            conv = SWING and NEXT_WEEK and sc >= M["conv"]
            con, why_c = astro_contract(n, d, want, price, budget, replay, week="next", when=at(d, mn + 5)) if conv else (None, "")
            if con: why_c += f" - high conviction ({sc:.3f} >= {M['conv']:.3f})"
            else: conv = False; con, why_c = astro_contract(n, d, want, price, budget, replay, when=at(d, mn + 5))
            if not con:
                tg(f"Skipped {n} {want.upper()}: no contract under ${MAX_PREMIUM:g} that fits the size"); skipped.add((n, side)); continue
            if flip: why_c += f" - FLIP: the earlier {n} {'PUT' if side > 0 else 'CALL'} is closed"
            if again: why_c += f" - RE-ENTRY: fresh {want} flow after the earlier {n} {want.upper()} closed"
            xp_n = date.fromisoformat(con["expiration_date"])
            entry = exits_for({"name": n, "side": side, "occ": con["symbol"], "stop": 0.0, "t2": 0.0, "m": mn, "day": d,
                               "until": hold_until(d, xp_n, NEXT_WEEK_DAYS if conv else None), "conv": conv})
            plan = (f"PLAY {n} {'CALL' if side > 0 else 'PUT'} {float(con['strike_price']):g} exp {xp_n:%m/%d}"
                    f"{' (0DTE)' if xp_n == d else ''} ({con['symbol']}) - {why_c}\n"
                    f"Stock {price:.2f} | Astro-likeness {sc:.2f} | {'call' if side > 0 else 'put'} buying ${f['_buy'] / 1e6:,.2f}M "
                    f"in 15 min vs {'puts' if side > 0 else 'calls'} ${f['_oth'] / 1e6:,.2f}M"
                    f"{' | broke the 15-min range' if f['or_break'] else ''}{' | SPY moving the same way' if f['spy_mom15'] > 0 else ''}\n"
                    f"exits: {exit_text(entry)} | Desk {w} ({lean:+d})"
                    + (f"\nFlow read is {LAG} min delayed (free data)" if LAG else ""))
            entry["plan"] = plan
            if replay:
                r = replay_swing(d, entry) if entry.get("swing") else replay_outcome(d, entry, mode="option")
                entry["r"] = r
                if r and "/" in r[2]: entry["exit_at"] = datetime.strptime(f"{d.year}/{r[2]}", "%Y/%m/%d %H:%M").replace(tzinfo=ET)
                elif r: entry["exit_at"] = at(d, int(r[2].split(":")[0]) * 60 + int(r[2].split(":")[1]))
                else: entry["exit_at"] = at(d, 960)
                tg("[replay] " + plan); trades.append(entry); recent.append(entry); continue
            o, err = buy(entry["occ"], budget, 0.0, 0.0, entry["until"] if entry["swing"] else None)
            if not o:
                tg(f"Skipped {n}: {err}\n{plan}"); continue
            entry.update(qty=int(float(o["filled_qty"])), fill=float(o["filled_avg_price"]))
            place_target(entry)
            tg(f"ENTRY {entry['qty']}x @ ${entry['fill']:.2f}\n{plan}")
            trades.append(entry); open_t.append(entry); recent.append(entry)
        for smag, n, side in sorted(shadow_c, key=lambda z: -z[0]):   # shadow: log only, no orders, no Telegram
            if n in shadow_done: continue
            shadow_done.add(n)
            try:
                want = "call" if side > 0 else "put"
                con, _ = astro_contract(n, d, want, sb[n][mn]["c"], ob.RISK * 10000.0, replay, when=at(d, mn + 5))
                if not con: log(f"SHADOW MAG {d} {at(d, mn + 5):%H:%M} {n} {want} score {smag:.3f}: no contract"); continue
                log(f"SHADOW MAG {d} {at(d, mn + 5):%H:%M} {n} {want.upper()} {con['symbol']} score {smag:.3f}")
                if replay:
                    se = exits_for({"name": n, "side": side, "occ": con["symbol"], "stop": 0.0, "t2": 0.0, "m": mn, "day": d,
                                    "until": hold_until(d, date.fromisoformat(con["expiration_date"]), None), "conv": False})
                    r = replay_outcome(d, se, mode="option")
                    log(f"SHADOW RESULT {d} {n} {want.upper()} {con['symbol']}: {r}")
            except Exception as ex:
                log(f"SHADOW MAG error {n}: {ex}")
        if not replay and open_t: manage(open_t, d, mn)
        m += 5
    if replay:
        tot, res = 0.0, []
        for t in trades:
            r = t["r"]
            if not r: log(f"[replay] {t['name']}: no option bars to score"); continue
            ret, why_x, tx, e, xp = r; usd = ob.RISK * 10000 * ret; tot += usd
            same = replay_outcome(d, t, mode="option") if t.get("swing") else r  # the same play sold by the day rules
            tag = (" [next week]" if t.get("conv") else " [swing]") if t.get("swing") else ""
            res.append((d, t["name"] + tag, "CALL" if t["side"] > 0 else "PUT", f"{at(d, t['m'] + 5):%H:%M}", tx, why_x, e, xp, ret,
                        same[0] if same else ret))
            tg(f"[replay] {t['name']} exit {tx} ({why_x}): option ${e:.2f} -> ${xp:.2f}, {ret:+.0%} after costs = {usd:+,.0f}")
        tg(f"[replay {d}] {len(trades)} plays, total {tot:+,.0f}"); return res
    tg(f"Flow bot scan done for today: {len(trades)} plays, {len(open_t)} still open (managed until 15:45)")
    finish(open_t, d, len(trades))


def finish(open_t, d, n_trades):
    had = bool(open_t)
    while open_t and now() < at(d, 945):
        if out_of_time():
            log("run time limit: handing off open positions to the next run"); hand_off(); return
        manage(open_t, d, bar_start(now()) - 5); time.sleep(30)
    for t in list(open_t):
        if not t.get("until") or t["until"] <= d: exit_trade(t, open_t, "15:45 close")
    if had and not open_t:
        tg(f"Flow bot: all positions closed ({n_trades} plays today). Virtual account ${ob.sizing_equity(0):,.2f}")
    elif had:
        tg(f"Flow bot: day plays closed ({n_trades} plays today). Holding {len(open_t)} swing play(s) overnight: "
           + "; ".join(f"{t['name']} {OCC.match(t['occ']).group(3)} (paid ${t['fill']:.2f}, sell by {t['until']:%a %m/%d}"
                       f"{', stop at +' + format(SWING_LOCK, '.0%') if t.get('locked') else ''})" for t in open_t)
           + f". Virtual account ${ob.sizing_equity(0):,.2f}")


def replay_outcome(d, t, levels=True, target=EXIT_AT_TARGET, mode=None):
    """Walk the rest of the day with the live exit rules; price the option from its 5-min trade bars.
    levels=False: the backtested exit only (5-min close back across VWAP, else 15:45)."""
    sb = stock_bars([t["name"]], d, "sip")[t["name"]]
    js = get(DATA, "/v1beta1/options/bars", symbols=t["occ"], timeframe="5Min", start=at(d, 570).isoformat(),
             end=at(d, 960).isoformat(), limit=10000)
    ob_ = {bar_start(datetime.fromisoformat(x["t"].replace("Z", "+00:00")).astimezone(ET)): x
           for x in (js.get("bars") or {}).get(t["occ"], [])}
    tin = t["m"] + 5; ks = sorted(k for k in ob_ if k >= tin)
    if not ks: return None
    e = ob_[ks[0]]["o"]; side = t["side"]; why, xm, nxt = "15:45 close", 940, False
    hs = lambda q: max(0.02, 0.03 * q)
    if (mode or EXIT_MODE) == "option":
        xp = None
        for k in ks:
            if k > 940: break
            b = ob_[k]
            if b["l"] <= e * (1 - SL_PCT): xp, why, xm = min(b["o"], e * (1 - SL_PCT)), f"stop -{SL_PCT:.0%}", k; break
            if b["h"] >= e * (1 + TP_PCT): xp, why, xm = (max(b["o"], e * (1 + TP_PCT)) if k > ks[0] else e * (1 + TP_PCT)), f"target +{TP_PCT:.0%}", k; break
        if xp is None: xp = ob_[max(k for k in ks if k <= 940)]["c"] if any(k <= 940 for k in ks) else ob_[ks[0]]["c"]
        return (max(0.0, xp - hs(xp)) - (e + hs(e))) / (e + hs(e)), why, f"{xm // 60}:{xm % 60:02d}", e, xp
    for k in sorted(k for k in sb if tin <= k <= 940):
        b = sb[k]
        if levels and side * ((b["l"] if side > 0 else b["h"]) - t["stop"]) <= 0: why, xm = f"stop {t['stop']:.2f}", k; break
        if levels and target and side * ((b["h"] if side > 0 else b["l"]) - t["t2"]) >= 0: why, xm = f"target {t['t2']:.2f}", k; break
        if (b["c"] > b["vwap"]) != (side == 1): why, xm, nxt = "back across VWAP", k, True; break
    if nxt:
        later = [k for k in ob_ if k > xm]; xp = ob_[min(later)]["o"] if later else ob_[max(k for k in ob_ if k <= xm)]["c"]
    else:
        xp = ob_[max(k for k in ob_ if k <= max(xm, ks[0]))]["c"]
    hs = lambda q: max(0.02, 0.03 * q)
    return (max(0.0, xp - hs(xp)) - (e + hs(e))) / (e + hs(e)), why, f"{xm // 60}:{xm % 60:02d}", e, xp


def replay_swing(d, t):
    """A swing play on past days: 5-min option bars from entry to its hold date, the live swing rules (targets and
    stops watched from 9:35 on later days, so an overnight gap fills at that bar's open), else the 15:45 bar."""
    out, tok = [], None
    while True:
        end = min(at(t["until"], 960), now() - timedelta(minutes=16))  # free plan: bars must be 15+ min old
        p = dict(symbols=t["occ"], timeframe="5Min", start=at(d, 570).isoformat(), end=end.isoformat(), limit=10000)
        if tok: p["page_token"] = tok
        js = get(DATA, "/v1beta1/options/bars", **p); out += (js.get("bars") or {}).get(t["occ"], []); tok = js.get("next_page_token")
        if not tok: break
    bars = [(ts(x["t"]), x) for x in out]
    bars = [(u, x) for u, x in bars if 570 <= bar_start(u) < 960 and (u.date() > d or bar_start(u) >= t["m"] + 5)
            and (u.date() == d or bar_start(u) >= 575)]
    if not bars: return None
    e = bars[0][1]["o"]; tp, sl = t["tp"], t["sl"]; locked, xp, why, xt = False, None, None, None
    for i, (u, x) in enumerate(bars):
        if u.date() == t["until"] and bar_start(u) > 940: break
        floor = e * (1 + SWING_LOCK) if locked else e * (1 - sl)
        if x["l"] <= floor:
            xp, why, xt = (min(x["o"], floor) if i else floor), (f"locked-in +{SWING_LOCK:.0%}" if locked else f"stop -{sl:.0%}"), u; break
        if x["h"] >= e * (1 + tp):
            xp, why, xt = (max(x["o"], e * (1 + tp)) if i else e * (1 + tp)), f"target +{tp:.0%}", u; break
        if x["h"] >= e * (1 + SWING_LOCK_AT): locked = True
        xt = u
    if xp is None:
        last = [(u, x) for u, x in bars if u <= xt]; xt, xp = last[-1][0], last[-1][1]["c"]
        why = f"held to {t['until']:%m/%d} 15:45" if xt.date() == t["until"] else f"still open after {xt:%m/%d} (last price)"
    hs = lambda q: max(0.02, 0.03 * q)
    return (max(0.0, xp - hs(xp)) - (e + hs(e))) / (e + hs(e)), why, f"{xt:%m/%d %H:%M}", e, xp


def wait(t_until, open_t, d):
    while now() < t_until:
        if open_t and EXIT_MODE == "option": manage(open_t, d, bar_start(now()) - 5)
        time.sleep(min(30, max(1, (t_until - now()).total_seconds())))


def place_target(t):
    tp = t.get("tp", TP_PCT); lim = round(t["fill"] * (1 + tp), 2)
    try:  # option orders are day orders: a swing's target is placed again each morning
        req("POST", TRADE + "/v2/orders", {"symbol": t["occ"], "qty": str(t["qty"]), "side": "sell", "type": "limit",
                                           "limit_price": f"{lim:.2f}", "time_in_force": "day",
                                           "client_order_id": f"flow-x-target-{int(time.time())}"})
        t["need_target"] = False
    except Exception as e:
        t["need_target"] = False
        tg(f"Could not place the +{tp:.0%} sell order for {t['name']}: {e} (will sell at the target on the next check)")


def cancel_open_sells(occ):
    for o in get(TRADE, "/v2/orders", status="open", symbols=occ, limit=50):
        if o["side"] == "sell":
            try: req("DELETE", TRADE + f"/v2/orders/{o['id']}")
            except Exception: pass
    time.sleep(1)


def manage(open_t, d, m):
    if EXIT_MODE == "option":
        if not at(d, 575) <= now() < at(d, 960): return  # from 9:35 (opening quotes are wide) to the close
        held = {p["symbol"]: int(float(p["qty"])) for p in ob.option_positions()}
        for t in list(open_t):
            tp, sl = t.get("tp", TP_PCT), t.get("sl", SL_PCT)
            if held.get(t["occ"], 0) == 0:  # the +TP limit order filled
                sold = [o for o in get(TRADE, "/v2/orders", status="closed", symbols=t["occ"], limit=20)
                        if o["side"] == "sell" and float(o.get("filled_qty") or 0) > 0]
                px = float(sold[0]["filled_avg_price"]) if sold else t["fill"] * (1 + tp)
                tg(f"EXIT {t['name']} (target +{tp:.0%}) @ ${px:.2f}: {(px - t['fill']) * t['qty'] * 100:+,.0f} "
                   f"({px / t['fill'] - 1:+.0%})"); t["exit_at"] = now(); open_t.remove(t); continue
            if t.get("until") and t["until"] < d:
                exit_trade(t, open_t, "past its hold date"); continue
            if t.get("need_target"): place_target(t)
            bid, ask = ob.option_quote(t["occ"]); mid = (bid + ask) / 2 if bid > 0 and ask > 0 else bid
            if t.get("swing") and not t.get("locked") and mid >= t["fill"] * (1 + SWING_LOCK_AT):
                t["locked"] = True
                tg(f"{t['name']} swing is up {mid / t['fill'] - 1:+.0%}: stop moved up to +{SWING_LOCK:.0%} "
                   f"(${t['fill'] * (1 + SWING_LOCK):.2f})")
            floor = t["fill"] * (1 + SWING_LOCK) if t.get("locked") else t["fill"] * (1 - sl)
            if mid > 0 and mid <= floor:
                exit_trade(t, open_t, f"locked-in +{SWING_LOCK:.0%}" if t.get("locked") else f"stop -{sl:.0%}")
            elif mid >= t["fill"] * (1 + tp) * 1.02: exit_trade(t, open_t, f"target +{tp:.0%}")  # limit missing
        return
    px = ob.last_price([t["name"] for t in open_t])
    sb = stock_bars(list({t["name"] for t in open_t}), d, "iex", end=at(d, m + 5))
    for t in list(open_t):
        p, s = px.get(t["name"]), sb.get(t["name"], {}).get(m)
        if p is None: continue
        if t["side"] * (p - t["stop"]) <= 0: exit_trade(t, open_t, f"stop {t['stop']:.2f}")
        elif EXIT_AT_TARGET and t["side"] * (p - t["t2"]) >= 0: exit_trade(t, open_t, f"target {t['t2']:.2f}")
        elif s and m > t["m"] and (s["c"] > s["vwap"]) != (t["side"] == 1): exit_trade(t, open_t, "back across VWAP")


def exit_trade(t, open_t, why):
    try:
        cancel_open_sells(t["occ"])
        o = sell(t["occ"], t["qty"], why); px = float(o.get("filled_avg_price") or 0)
        pnl = (px - t["fill"]) * t["qty"] * 100
        tg(f"EXIT {t['name']} ({why}) @ ${px:.2f}: {pnl:+,.0f} ({px / t['fill'] - 1:+.0%})")
    except Exception as e:
        tg(f"EXIT FAILED {t['name']} ({why}): {e} - retrying next check"); return
    t["exit_at"] = now(); open_t.remove(t)


def main(phase, arg=None):
    if phase == "record":
        if arg:
            a, b = (arg.split(":") + [arg])[:2]
            days = [date.fromisoformat(x["date"]) for x in get(TRADE, "/v2/calendar", start=a, end=b)]
        else:
            days = [now().date()] if now() >= at(now().date(), 960) else []
            cal = get(TRADE, "/v2/calendar", start=now().date().isoformat(), end=now().date().isoformat())
            if not cal or cal[0]["date"] != now().date().isoformat(): days = []
        record(days); return
    if phase == "replay":
        a, b = (arg.split(":") + [arg])[:2]  # one day, or a range "YYYY-MM-DD:YYYY-MM-DD"
        cal = get(TRADE, "/v2/calendar", start=a, end=b); allr = []
        for x in cal:
            if x.get("close", "16:00") != "16:00" and os.environ.get("REPLAY_EARLY") != "1":
                log(f"{x['date']}: early close, skipped"); continue
            allr += (run_model if SIGNAL_MODE == "model" else run)(date.fromisoformat(x["date"]), replay=True) or []
        if allr:
            log("REPLAY TABLE (day, name, side, entry, exit, why, option in, option out, return after costs, "
                f"{'the same play sold the same day (+100%/-50%)' if EXIT_MODE == 'option' else 'return with the option +100%/-50% exit'}):")
            for r in allr: log("  " + " | ".join([str(r[0]), r[1], r[2], r[3], r[4], r[5], f"{r[6]:.2f}", f"{r[7]:.2f}",
                                                   f"{r[8]:+.0%}", f"{r[9]:+.0%}"]))
            for lab, i in ((f"bot's exits ({EXIT_MODE}{', swings held' if SWING else ''})", 8),
                           ("same plays, all sold the same day (+100%/-50%)" if EXIT_MODE == "option" else "other exit (option)", 9)):
                rets = [r[i] for r in allr]
                log(f"REPLAY SUMMARY {a}..{b} [{lab}]: {len(rets)} plays, win {sum(x > 0 for x in rets) / len(rets):.0%}, "
                    f"avg {sum(rets) / len(rets):+.1%}, median {statistics.median(rets):+.1%}, "
                    f"P&L at 3% of $10k per play {sum(rets) * ob.RISK * 10000:+,.0f}")
        return
    d = now().date()
    cal = get(TRADE, "/v2/calendar", start=d.isoformat(), end=d.isoformat())
    if not cal or cal[0]["date"] != d.isoformat():
        log("market closed today"); return
    if cal[0].get("close", "16:00") != "16:00":
        log("early-close day: the flow bot does not trade")
        if phase == "auto" and first_run_today(d):
            tg(f"Flow bot (paper): {d:%a %b %d} is an early-close day (market closes {cal[0]['close']} ET), so it is not trading today.")
        return
    if phase == "auto":
        ob.account()  # paper-only check
        if now() >= at(d, 960):
            log("market closed for the day"); return
        if now() < at(d, 525):  # started early (the 7:07 cron): wait for 8:45, then build the baselines
            log("early start: waiting until 8:45 ET"); ob.sleep_until(at(d, 525))
        if bar_start(now()) > SCAN_LAST + 5 + LAG:  # scanning is over: manage whatever is open, close at 15:45
            ot = open_entries(d); log(f"after the scan window: {len(ot)} open flow positions")
            finish(ot, d, len(today_entries(d))); return
        (run_model if SIGNAL_MODE == "model" else run)(d)
    elif phase == "status":
        ob.account(); log(f"today's plays: {today_entries(d)}; open: {open_entries(d)}")


def first_run_today(d):
    """True if this is the earliest run of this workflow today (so a once-a-day Telegram note is sent once)."""
    try:
        import json, urllib.request
        repo, rid, tok = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_RUN_ID"), os.environ.get("GITHUB_TOKEN")
        if not (repo and rid and tok): return True
        wf = os.environ.get("GITHUB_WORKFLOW_REF", "").split("@")[0].split("/")[-1] or "flow-bot.yml"
        since = at(d, 0).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")   # midnight ET, in UTC
        rq = urllib.request.Request(f"https://api.github.com/repos/{repo}/actions/workflows/{wf}/runs?per_page=30&created=%3E%3D{since}",
                                    headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"})
        runs = json.load(urllib.request.urlopen(rq, timeout=15)).get("workflow_runs", [])
        live = [r for r in runs if r["event"] == "schedule" or (r["event"] == "workflow_dispatch" and "replay" not in (r.get("display_title") or "").lower())]
        return not any(r["id"] < int(rid) for r in live)
    except Exception:
        return True


if __name__ == "__main__":
    try:
        main(sys.argv[1] if len(sys.argv) > 1 else "replay", sys.argv[2] if len(sys.argv) > 2 else None)
    except SystemExit:
        raise
    except Exception as e:
        tg(f"FLOW BOT ERROR: {e}"); raise
