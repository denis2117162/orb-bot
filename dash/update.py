"""Desk updater: writes one encrypted status file for the web page in docs/. Read-only: it only ever sends GET requests
to Alpaca, so it cannot place, change or cancel an order, and it shares no state with flow_bot.py.

  live    every 5 minutes while the market is open: orders, positions, the market lean, what the bot is doing
  daily   after the close: market reading, best performers, watchlist screen, and the day's details from the bot's log

The file goes to the desk-data branch (one commit, replaced each time). AES-256-GCM, key = PBKDF2-SHA256 of the
DASH_PASSCODE secret. Nothing private is printed, because this repo's run logs are public.
"""
import base64, csv, io, json, math, os, re, subprocess, sys, tempfile, time, urllib.error, urllib.parse, urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
ET = ZoneInfo("America/New_York")
TRADE, DATA = "https://paper-api.alpaca.markets", "https://data.alpaca.markets"
REPO, BRANCH = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("DESK_BRANCH", "desk-data")
FIRST = date(2026, 12, 3)        # first day of the current rules
START = 10090.0                  # virtual account that morning ($10,000 plus Dec 2's +$90)
ITER = 600_000
OCC = re.compile(r"^([A-Z]+)(\d{6})([CP])(\d{8})$")
SECTORS = {"XLK": "Technology", "XLF": "Financials", "XLE": "Energy", "XLV": "Health care", "XLY": "Consumer discretionary",
           "XLP": "Consumer staples", "XLI": "Industrials", "XLB": "Materials", "XLU": "Utilities", "XLRE": "Real estate",
           "XLC": "Communication"}


def now(): return datetime.now(ET)
def log(x): print(f"[{now():%H:%M:%S}] {x}", flush=True)


def get(base, path, **p):
    url = base + path + ("?" + urllib.parse.urlencode(p) if p else "")
    h = {"APCA-API-KEY-ID": os.environ["ALPACA_KEY_ID"], "APCA-API-SECRET-KEY": os.environ["ALPACA_SECRET_KEY"]}
    for k in range(7):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=40) as r: return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or k == 6: raise RuntimeError(f"GET {path}: HTTP {e.code}") from None
        except (urllib.error.URLError, TimeoutError):
            if k == 6: raise RuntimeError(f"GET {path}: no answer") from None
        time.sleep(min(40, 4 * 2 ** k))


def gh(path):
    r = urllib.request.Request("https://api.github.com/" + path, headers={"Accept": "application/vnd.github+json", "User-Agent": "desk"})
    r.add_unredirected_header("Authorization", "Bearer " + os.environ["GH_TOKEN"])   # not sent on to the log storage host
    try:
        with urllib.request.urlopen(r, timeout=60) as f: return f.read().decode(errors="replace")
    except urllib.error.HTTPError as e: raise RuntimeError(f"GitHub: HTTP {e.code}") from None


def ts(x): return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", x.replace("Z", "+00:00"))).astimezone(ET)


# ------------------------------------------------------------------ encrypted file
def key(salt):
    return PBKDF2HMAC(hashes.SHA256(), 32, salt, ITER).derive(os.environ["DASH_PASSCODE"].encode())


def git(*a, cwd=ROOT): return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True)


def load():
    """The last file this passcode can open, else a fresh start."""
    if git("fetch", "--depth", "1", "origin", BRANCH).returncode: return {}, os.urandom(16)
    try:
        f = json.loads(git("show", "FETCH_HEAD:desk.json").stdout); salt = base64.b64decode(f["salt"])
        return json.loads(AESGCM(key(salt)).decrypt(base64.b64decode(f["iv"]), base64.b64decode(f["ct"]), None)), salt
    except Exception as e:
        log(f"starting fresh ({type(e).__name__})"); return {}, os.urandom(16)


def save(S, salt, k=[None, None]):
    if k[0] != salt: k[:] = [salt, key(salt)]
    S["t"] = datetime.now(timezone.utc).isoformat(timespec="seconds"); iv = os.urandom(12)
    ct = AESGCM(k[1]).encrypt(iv, json.dumps(S, separators=(",", ":")).encode(), None)
    b = lambda x: base64.b64encode(x).decode()
    url = git("remote", "get-url", "origin").stdout.strip(); hdr = git("config", "--get-regexp", r"^http\..*extraheader$").stdout.split(None, 1)
    with tempfile.TemporaryDirectory() as d:
        Path(d, "desk.json").write_text(json.dumps({"v": 1, "t": S["t"], "iter": ITER, "salt": b(salt), "iv": b(iv), "ct": b(ct)}))
        git("init", "-q", cwd=d)
        if len(hdr) == 2: git("config", hdr[0], hdr[1].strip(), cwd=d)
        git("add", "desk.json", cwd=d)
        git("-c", "user.name=desk", "-c", "user.email=desk@users.noreply.github.com", "commit", "-qm", "Desk update", cwd=d)
        for _ in range(3):
            if git("push", "-qf", url, f"HEAD:refs/heads/{BRANCH}", cwd=d).returncode == 0: log(f"saved ({len(ct) // 1024} KB)"); return
            time.sleep(5)
    log("could not push the update")


# ------------------------------------------------------------------ the bot: orders, positions, log
WHY = [("target", "target"), ("lockedin", "raised stop"), ("stop", "stop"), ("1545", "Close"), ("past", "Past hold date")]


def why_sold(o):
    w = re.sub(r"^flow-x-|-\d+$", "", o.get("client_order_id") or "")
    return next((b for a, b in WHY if w.startswith(a)), "Sold")


def rules():
    y = (ROOT / ".github/workflows/flow-bot.yml").read_text(); out = {}
    for k in ("RISK_PER_TRADE MAX_TRADES DAILY_LOSS_LIMIT MAX_PREMIUM TP_PCT SL_PCT SWING_TP SWING_SL SWING_LOCK_AT SWING_LOCK "
              "FLIP NEXT_WEEK").split():
        m = re.search(rf'^\s+{k}: "([\d.]+)"', y, re.M)
        if m: out[k] = float(m[1])
    return out


def trades(S):
    R = S["rules"]; orders, after = {}, datetime(FIRST.year, FIRST.month, FIRST.day, tzinfo=ET).isoformat()
    while True:
        pg = get(TRADE, "/v2/orders", status="all", after=after, limit=500, direction="asc")
        fresh = [o for o in pg if o["id"] not in orders]; orders.update({o["id"]: o for o in pg})
        if len(pg) < 500 or not fresh: break
        after = pg[-1]["submitted_at"]
    done = sorted((o for o in orders.values() if float(o.get("filled_qty") or 0) > 0 and OCC.match(o.get("symbol") or "")),
                  key=lambda o: o["filled_at"] or o["submitted_at"])
    lots, tr = {}, []
    for o in done:
        t, px, q = ts(o["filled_at"] or o["submitted_at"]), float(o["filled_avg_price"]), int(float(o["filled_qty"]))
        cid, occ = o.get("client_order_id") or "", o["symbol"]
        if o["side"] == "buy" and cid.startswith("flow-"):
            m = OCC.match(occ); u = re.search(r"-u(\d{6})-", cid); ex = datetime.strptime(m[2], "%y%m%d").date()
            until = datetime.strptime(u[1], "%y%m%d").date() if u else t.date(); sw = until > t.date()
            e = dict(d=f"{t:%Y-%m-%d}", t=f"{t:%H:%M}", n=m[1], s=m[3], k=int(m[4]) / 1000, exp=f"{ex:%m/%d}", q=q, px=px, sw=sw,
                     until=until.isoformat(), occ=occ, **S["plans"].get(f"{t:%Y-%m-%d} {occ}", {}))
            lots.setdefault(occ, []).append(e)
        elif o["side"] == "sell":
            while q > 0 and lots.get(occ):
                e = lots[occ][0]; n = min(q, e["q"]); w = why_sold(o)
                if w in ("target", "stop"):
                    w = f"{w} {'+' if w == 'target' else '-'}{R[('SWING_' if e['sw'] else '') + ('TP' if w == 'target' else 'SL') + ('' if e['sw'] else '_PCT')]:.0%}"
                tr.append(dict(e, q=n, xd=f"{t:%Y-%m-%d}", xt=f"{t:%H:%M}", xpx=px, pnl=round((px - e["px"]) * n * 100),
                               pct=round((px / e["px"] - 1) * 100), x=w))
                e["q"] -= n; q -= n
                if not e["q"]: lots[occ].pop(0)
    op = [e for l in lots.values() for e in l]
    if op:
        held = {p["symbol"]: p for p in get(TRADE, "/v2/positions")}
        op = [e for e in op if e["occ"] in held]   # an expired lot has no sell order
        sn = get(DATA, "/v1beta1/options/snapshots", symbols=",".join({e["occ"] for e in op}), feed="indicative").get("snapshots", {}) if op else {}
        for e in op:
            qt = (sn.get(e["occ"]) or {}).get("latestQuote") or {}; b, a = float(qt.get("bp") or 0), float(qt.get("ap") or 0)
            if b and a: e.update(now=round((b + a) / 2, 2), at=ts(qt["t"]).isoformat(timespec="minutes"))
            elif held[e["occ"]].get("current_price"): e.update(now=float(held[e["occ"]]["current_price"]), at=None)
            k = f"{e['d']} {e['occ']}"
            if e["sw"] and e.get("now", 0) >= e["px"] * (1 + R["SWING_LOCK_AT"]) and k not in S["locked"] and now().hour < 16: S["locked"].append(k)
            lk = k in S["locked"]; tp, sl = (R["SWING_TP"], R["SWING_SL"]) if e["sw"] else (R["TP_PCT"], R["SL_PCT"])
            e.update(lock=lk, stop=round(e["px"] * (1 + R["SWING_LOCK"] if lk else 1 - sl), 2), tp=round(e["px"] * (1 + tp), 2))
    S["tr"], S["op"] = tr, op
    S["cash"] = START + sum(t["pnl"] for t in tr) - sum(e["px"] * e["q"] * 100 for e in op)


def read_log(S, txt):
    """One bot run's log -> plan details, session events, start time. Replays are skipped."""
    if "TG: [replay" in txt or re.search(r"REPLAY \d{4}-", txt): return
    seen = {(d, json.dumps(e)) for d, l in S["ses"].items() for e in l}; fresh = {}
    for m in re.finditer(r"\[(\d{4}-\d\d-\d\d) (\d\d:\d\d):\d\d E[SD]T\] (.*)", txt):
        d, t, x = m.groups()
        sh = re.match(r"SHADOW MAG (\S+) \S+ (\w+) (CALL|PUT) (\w+) score ([\d.]+)", x)
        if sh:
            r = [sh[1], sh[2], sh[3].lower(), int(sh[4][-8:]) / 1000, float(sh[5])]
            if r not in S["shadow"]: S["shadow"].append(r)
            continue
        if not x.startswith("TG: ") or d < FIRST.isoformat() or not "08:30" <= t < "16:00": continue
        x = x[4:]; e = None
        p = re.match(r"ENTRY \d+x @ \$[\d.]+ \| PLAY .*?\(([A-Z]+\d{6}[CP]\d{8})\)", x)
        if p:
            parts = [a.strip() for a in x.split("|")]; i = next((k for k, a in enumerate(parts) if a.startswith("Astro-like")), None); why = []
            for a in parts[i + 1:] if i is not None else []:
                if re.match(r"exits|Desk|Flow read|level|support|resist|Levels", a): break
                why.append(a)
            g = lambda r: (re.search(r, x) or [None, 0])[1]
            S["plans"][f"{d} {p[1]}"] = dict(stk=float(g(r"Stock ([\d.]+)")), score=float(g(r"likeness ([\d.]+)")), hi="high conviction" in x, why=why)
            continue
        k = re.match(r"DESK \S+: leaning \w+ \(([+-]?\d)/4\) - (.*)", x)
        if k: e = [t, "desk", int(k[1]), k[2]]
        elif x.startswith("Flow bot on"): S["starts"][d] = min(t, S["starts"].get(d, "99")); e = [t, "on"]
        elif x.startswith("Skipped"): e = [t, "skip", x.split("|")[0][:130]]
        elif "stop moved" in x:
            e = [t, "lock", x[:110]]; n = x.split()[0]
            for q in S["plans"]:
                if re.match(rf"\S+ {n}\d", q) and q[:10] <= d and q not in S["locked"] and q[-15:-9] >= d[2:].replace("-", ""): S["locked"].append(q)
        elif "FAILED" in x or "ERROR" in x: e = [t, "err", re.sub(r"(POST|GET|DELETE) \S+ -> ", "", x)[:150]]
        elif "scan done" in x: e = [t, "done"]
        elif "early-close" in x: e = [t, "note", x[:150]]
        if e and (d, json.dumps(e)) not in seen:
            o = fresh.setdefault(d, [])
            if e[1] in ("on", "done", "skip") and any(a[1:] == e[1:] for a in o + [b for b in S["ses"].get(d, []) if not S["drawn"].get(d)]): continue
            o.append(e)
    for d, l in fresh.items():
        if S["drawn"].pop(d, None): S["ses"][d] = []     # the log replaces what was worked out live
        S["ses"][d] = sorted(S["ses"].get(d, []) + l, key=lambda e: e[0])


def bot_log(S):
    runs, pg = [], 1
    while pg <= 10:
        js = json.loads(gh(f"repos/{REPO}/actions/workflows/flow-bot.yml/runs?per_page=100&page={pg}&created=>={FIRST}"))["workflow_runs"]
        runs += js; pg += 1
        if len(js) < 100: break
    act = [r for r in runs if r["status"] == "in_progress"]; S["bot"] = {"on": bool(act), "since": min((r["run_started_at"] for r in act), default=None)}
    for r in sorted(runs, key=lambda r: r["run_started_at"]):
        if r["status"] != "completed" or r["id"] in S["read"]: continue
        secs = (ts(r["updated_at"]) - ts(r["run_started_at"])).total_seconds()
        try:
            if secs > 60:
                j = json.loads(gh(f"repos/{REPO}/actions/runs/{r['id']}/jobs"))["jobs"]
                if j: read_log(S, gh(f"repos/{REPO}/actions/jobs/{j[0]['id']}/logs"))
            S["read"].append(r["id"])
        except RuntimeError as e: log(str(e))


def lean(S):
    """Today's market lean, worked out with the bot's own function, until the bot's log is available."""
    import flow_bot as fb
    n = now(); d = n.date()
    if n.hour * 60 + n.minute < 592: return
    m = min(955, (n.hour * 60 + n.minute - 2) // 5 * 5 - 5); sb = fb.stock_bars(["SPY", "QQQ", "IWM"] + list(SECTORS) + ["VIXY"], d, "iex", end=fb.at(d, m + 5))
    k = d.isoformat(); prev = None; ev = []
    for b in sorted(x for x in sb.get("SPY", {}) if 585 <= x <= m):
        v, why = fb.desk_lean(sb, b); w = fb.lean_word(v)
        if w != prev: ev.append([f"{(b + 5) // 60:02d}:{(b + 5) % 60:02d}", "desk", v, why]); prev = w
        S["lean"] = {"d": k, "t": f"{(b + 5) // 60:02d}:{(b + 5) % 60:02d}", "v": v, "why": why}
    if k not in S["ses"] or S["drawn"].get(k): S["ses"][k] = ev; S["drawn"][k] = 1


# ------------------------------------------------------------------ market and stocks
def bars(syms, start):
    end = min(datetime.now(timezone.utc) - timedelta(minutes=16), datetime.now(timezone.utc)); raw = {}
    for i in range(0, len(syms), 100):
        tok = None
        while True:
            p = dict(symbols=",".join(syms[i:i + 100]), timeframe="1Day", feed="sip", adjustment="all", limit=10000, start=start, end=end.strftime("%Y-%m-%dT%H:%M:%SZ"))
            if tok: p["page_token"] = tok
            js = get(DATA, "/v2/stocks/bars", **p); time.sleep(.5)
            for s, b in (js.get("bars") or {}).items(): raw.setdefault(s, {}).update({x["t"][:10]: x["c"] for x in b})
            tok = js.get("next_page_token")
            if not tok: break
    days = sorted(raw["SPY"])
    if now().hour * 60 + now().minute < 976 and days[-1] == now().date().isoformat(): days.pop()   # today's bar isn't final
    ix = {d: i for i, d in enumerate(days)}; P = {}
    for s, r in raw.items():
        a = np.full(len(days), np.nan)
        for d, c in r.items():
            if d in ix: a[ix[d]] = c
        P[s] = a
    return days, P


def sma(a, n):
    c = np.cumsum(np.insert(np.nan_to_num(a), 0, 0.0, axis=-1), axis=-1); out = np.full(a.shape, np.nan)
    out[..., n - 1:] = (c[..., n:] - c[..., :-n]) / n
    bad = np.cumsum(np.insert(np.isnan(a).astype(float), 0, 0.0, axis=-1), axis=-1); out[..., n - 1:][(bad[..., n:] - bad[..., :-n]) > 0] = np.nan
    return out


def chg(a, n):
    o = np.full(a.shape, np.nan); o[..., n:] = a[..., n:] / a[..., :-n] - 1; return o


def roll_max(a, n, f=np.nanmax):
    o = np.full(a.shape, np.nan)
    for i in range(n - 1, a.shape[-1]): o[..., i] = f(np.where(np.isnan(a[..., i - n + 1:i + 1]), -np.inf if f is np.nanmax else np.inf, a[..., i - n + 1:i + 1]), axis=-1)
    return o


def reading(P, A):
    """Seven votes of -1/0/+1 for every day. Bullish at +3 or more, bearish at -3 or less. Fixed before any test was run."""
    spy = P["SPY"]; s = lambda x, hi, lo: np.where(x > hi, 1, np.where(x < lo, -1, 0))
    br = np.nanmean(np.where(np.isnan(sma(A, 50)), np.nan, A > sma(A, 50)), axis=0) * 100
    nh, nl = np.nansum(A >= roll_max(A, 252), axis=0), np.nansum(A <= roll_max(A, 252, np.nanmin), axis=0)
    r = np.diff(np.log(spy), prepend=np.nan); vol = np.array([np.nanstd(r[max(1, i - 19):i + 1]) * math.sqrt(252) * 100 if i >= 20 else np.nan for i in range(len(r))])
    vm = np.array([np.nanmedian(vol[i - 251:i + 1]) if i >= 272 else np.nan for i in range(len(r))])
    q, w = P["QQQ"] > sma(P["QQQ"], 50), P["IWM"] > sma(P["IWM"], 50)
    V = [s(spy / sma(spy, 50), 1, 1), s(spy / sma(spy, 200), 1, 1), s(chg(spy, 20), .01, -.01), s(br, 60, 40), np.where(q & w, 1, np.where(~q & ~w, -1, 0)),
         s(-vol / vm, -1, -1.25), np.where(nh > 2 * nl, 1, np.where(nl > 2 * nh, -1, 0))]
    return np.array(V), dict(br=br, nh=nh, nl=nl, vol=vol, vm=vm)


def rank(x):
    o = np.full(len(x), np.nan); ok = ~np.isnan(x); o[ok] = np.argsort(np.argsort(x[ok])) / max(1, ok.sum() - 1); return o


def screen(A, F, i):
    """Strength screen: average rank of 12-month return skipping the last month, 6-month return and closeness to the
    52-week high, for stocks above their 50- and 200-day averages. Standard momentum inputs, fixed before testing."""
    sc = np.mean([rank(A[:, i - 21] / A[:, i - 252] - 1), rank(F["r126"][:, i]), rank(A[:, i] / F["hi"][:, i])], axis=0)
    return np.where((A[:, i] > F["m50"][:, i]) & (A[:, i] > F["m200"][:, i]), sc, np.nan)


def feats(A): return dict(r126=chg(A, 126), hi=roll_max(A, 252), m50=sma(A, 50), m200=sma(A, 200))


def universe():
    try: txt = urllib.request.urlopen("https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv", timeout=20).read().decode()
    except Exception: txt = (ROOT / "dash/sp500.csv").read_text()
    return {r["Symbol"]: (r["Security"], r["GICS Sector"]) for r in csv.DictReader(io.StringIO(txt))}


def markets(S):
    U = universe(); ETF = ["SPY", "QQQ", "IWM", "VIXY"] + list(SECTORS)
    old = S.get("test") or {}; test = not old or old["d"] < (now().date() - timedelta(days=30)).isoformat()
    days, P = bars(ETF + list(U), "2018-06-01" if test else (now().date() - timedelta(days=800)).isoformat())
    sy = [s for s in U if s in P]; A = np.array([P[s] for s in sy]); F = feats(A); z = len(days) - 1; spy = P["SPY"]
    log(f"{len(sy)} stocks, {len(days)} days to {days[-1]}")
    V, X = reading(P, A); tot = V.sum(0); word = np.where(tot >= 3, 1, np.where(tot <= -3, -1, 0))
    if test:
        f21 = np.full(z + 1, np.nan); f21[:-21] = spy[21:] / spy[:-21] - 1; ok = (np.arange(z + 1) >= 273) & ~np.isnan(f21); rd = {}
        for w in (1, 0, -1):
            x = f21[ok & (word == w)]; rd[str(w)] = [int(len(x)), round(float(np.mean(x)) * 100, 1), round(float(np.mean(x > 0)) * 100)] if len(x) else [0, 0, 0]
        ends = [i for i in range(273, z - 41) if days[i][:7] != days[i + 1][:7]]; ex, eq, one, ab = [], [], [], []
        for i in ends:
            sc = screen(A, F, i); top = np.argsort(np.where(np.isnan(sc), -1, sc))[::-1][:10]; top = top[~np.isnan(sc[top])]
            r = A[:, i + 42] / A[:, i] - 1; s = spy[i + 42] / spy[i] - 1
            if len(top) < 5: continue
            b = float(np.nanmean(r[top])); ab.append(b); ex.append(b - s); eq.append(b - float(np.nanmean(r))); one += [float(v) for v in r[top] if not np.isnan(v)]
        pc = lambda a, q: round(float(np.percentile(a, q)) * 100, 1)
        S["test"] = old = dict(d=now().date().isoformat(), since=days[273], read=rd, n=len(ex), beat=round(float(np.mean(np.array(ex) > 0)) * 100), avg=round(float(np.mean(ab)) * 100, 1),
                               ex=round(float(np.mean(ex)) * 100, 1), beateq=round(float(np.mean(np.array(eq) > 0)) * 100), exeq=round(float(np.mean(eq)) * 100, 1), worst=round(min(ab) * 100, 1),
                               one=[pc(one, q) for q in (10, 25, 50, 75, 90)], up=round(float(np.mean(np.array(one) > 0)) * 100))
    f = lambda x, n=1: None if np.isnan(x) else round(float(x), n); pr = lambda a, n: f((a[z] / a[z - n] - 1) * 100)
    m50, m200 = sma(spy, 50), sma(spy, 200)
    S["mk"] = dict(d=days[z], v=int(tot[z]), w=int(word[z]), votes=[
        ["S&P 500 against its 50-day average", int(V[0, z]), f"{f((spy[z] / m50[z] - 1) * 100):+}%"], ["S&P 500 against its 200-day average", int(V[1, z]), f"{f((spy[z] / m200[z] - 1) * 100):+}%"],
        ["S&P 500 over the last month", int(V[2, z]), f"{pr(spy, 20):+}%"], ["Stocks above their 50-day average", int(V[3, z]), f"{X['br'][z]:.0f}%"],
        ["Nasdaq 100 and small caps", int(V[4, z]), {1: "Both above average", 0: "Split", -1: "Both below average"}[int(V[4, z])]],
        ["How jumpy the market is", int(V[5, z]), f"{X['vol'][z]:.0f}% swings, usual {X['vm'][z]:.0f}%"], ["New 52-week highs and lows", int(V[6, z]), f"{int(X['nh'][z])} highs, {int(X['nl'][z])} lows"]],
        hist=[[days[i], f(spy[i], 2), int(tot[i])] for i in range(max(0, z - 125), z + 1)], lv=dict(spy=f(spy[z], 2), m50=f(m50[z], 2), m200=f(m200[z], 2)),
        sec=sorted([[n, pr(P[s], 5), pr(P[s], 21), pr(P[s], 63)] for s, n in SECTORS.items() if s in P], key=lambda r: -r[2]),
        ix=[[n, pr(P[s], 1), pr(P[s], 5), pr(P[s], 21), pr(P[s], 63)] for s, n in (("SPY", "S&P 500"), ("QQQ", "Nasdaq 100"), ("IWM", "Small caps"))])
    def row(j): return [sy[j], U[sy[j]][0], U[sy[j]][1], f(A[j, z], 2), pr(A[j], 21), pr(A[j], 63), pr(A[j], 126), [f(v / A[j, z - 126] * 100) for v in A[j, z - 126:z + 1:6]]]
    lead = {}
    for k, n in (("1", 21), ("3", 63), ("6", 126)):
        r = A[:, z] / A[:, z - n] - 1; lead[k] = [row(j) for j in np.argsort(np.where(np.isnan(r), -9, r))[::-1][:15]]
    sc = screen(A, F, z); top = [j for j in np.argsort(np.where(np.isnan(sc), -1, sc))[::-1][:10] if not np.isnan(sc[j])]
    S["st"] = dict(d=days[z], n=len(sy), lead=lead, spy=[pr(spy, 21), pr(spy, 63), pr(spy, 126)],
                   pick=[row(j) + [round(float(sc[j]) * 100), f((A[j, z] / F["hi"][j, z] - 1) * 100), f(F["m50"][j, z], 2), pr(A[j], 252)] for j in top])
    mon = days[z][:7]                                          # one list a month, graded from then on
    if mon not in S["book"]: S["book"][mon] = dict(d=days[z], s=[sy[j] for j in top])
    for b in S["book"].values():
        if b["d"] in days:
            i = days.index(b["d"]); e = min(z, i + 42); r = [A[sy.index(s), e] / A[sy.index(s), i] - 1 for s in b["s"] if s in sy]
            b.update(r=f(float(np.nanmean(r)) * 100), spy=f((spy[e] / spy[i] - 1) * 100), n=e - i)
    a = next(i for i, d in enumerate(days) if d >= FIRST.isoformat()); wk = {}
    for i in range(a, z + 1): wk.setdefault(date.fromisoformat(days[i]).strftime("%G-%V"), []).append(i)
    S["spy"] = dict(r=f((spy[z] / spy[a - 1] - 1) * 100, 2), d=days[z], wk=[[days[l[0]], f((spy[l[-1]] / spy[l[0] - 1] - 1) * 100, 2), f(float(np.std(np.diff(np.log(spy[l[0] - 1:l[-1] + 1])))) * math.sqrt(252) * 100, 0)] for l in wk.values() if len(l) > 2])


# ------------------------------------------------------------------ main
def calendar(S):
    d = now().date(); c = get(TRADE, "/v2/calendar", start=FIRST.isoformat(), end=(d + timedelta(days=10)).isoformat())
    S["cal"] = [x["date"] for x in c if x["date"] <= d.isoformat() and (x["date"] < d.isoformat() or now().hour >= 8)]
    nx = next(x for x in c if x["date"] > d.isoformat() or x["date"] == d.isoformat() and f"{now():%H:%M}" < x["close"]); S["next"] = [nx["date"], nx["open"], nx["close"]]
    for x in S["cal"]: S["ses"].setdefault(x, [])
    return next((x for x in c if x["date"] == d.isoformat()), None)


def step(name, f, S):
    try: f(S); S["bad"].pop(name, None)
    except Exception as e: log(f"{name} failed: {type(e).__name__}"); S["bad"][name] = f"{now():%Y-%m-%d %H:%M}"


def main():
    if len(os.environ.get("DASH_PASSCODE", "")) < 12:
        print("::notice::The DASH_PASSCODE secret is missing or shorter than 12 characters, so the desk was not updated."); return
    S, salt = load()
    for k, v in dict(ses={}, plans={}, starts={}, drawn={}, book={}, bad={}, read=[], locked=[], shadow=[], tr=[], op=[]).items(): S.setdefault(k, v)
    S["rules"] = rules(); S["first"], S["base"] = FIRST.isoformat(), START
    day = calendar(S); t0 = time.time()
    step("log", bot_log, S); step("trades", trades, S)
    while day and now().strftime("%H:%M") < "16:02" and now().strftime("%H:%M") < day["close"]:
        if now().strftime("%H:%M") >= "09:30": step("lean", lean, S)
        step("calendar", calendar, S); step("log", bot_log, S); step("trades", trades, S); save(S, salt)
        if time.time() - t0 > 335 * 60:
            subprocess.run(["gh", "workflow", "run", "desk.yml", "--ref", "main"]); return log("handing off")
        time.sleep(max(20, 300 - time.time() % 300 + 20))
    if day and "15:55" < now().strftime("%H:%M") < "16:17":   # the day's prices are final 15 minutes after the close
        time.sleep((now().replace(hour=16, minute=17, second=0, microsecond=0) - now()).total_seconds()); step("calendar", calendar, S)
    last = S["cal"][-2] if day and S["cal"][-1] == day["date"] and now().strftime("%H:%M") < "16:17" else S["cal"][-1]
    if (S.get("mk") or {}).get("d", "") < last: step("markets", markets, S)
    step("log", bot_log, S); step("trades", trades, S); save(S, salt)
    log("problems: " + (", ".join(S["bad"]) or "none"))


if __name__ == "__main__":
    main()
