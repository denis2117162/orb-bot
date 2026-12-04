"""Record the free live option quotes (Alpaca 'indicative' feed) for the contracts the flow bot reads.

Why: Alpaca keeps no history of option quotes, and the free trade feed has no buyer/seller side, so the bot guesses
the side from price ticks. Saving bid/ask every minute lets us later tell trades at the ask (buying) from trades at
the bid (selling) on these days, and retrain the model on that once Astro screenshots for the same days come in.
No orders, no Telegram. Output: one gzip CSV per segment (poll time, contract, quote time, bid, ask, bid size,
ask size), only rows whose quote changed. The workflow encrypts it before it leaves the runner (public repo).

usage: python quote_recorder.py HH:MM-HH:MM   (ET, e.g. 09:29-12:45)
"""
import csv, gzip, os, sys, time
from datetime import date, datetime, timedelta, timezone

import orb_bot as ob
import flow_bot as fb

DATA, ET = fb.DATA, fb.ET
MAX_REQ_MIN = int(os.environ.get("REC_MAX_REQ_MIN", "90"))  # leave most of the 200/min limit to the trading bot


def main(span):
    a, b = span.split("-")
    d = fb.now().date()
    if fb.now().weekday() >= 5: print("weekend"); return
    cal = fb.get(fb.TRADE, "/v2/calendar", start=d.isoformat(), end=d.isoformat())
    if not cal or cal[0]["date"] != d.isoformat(): print("market closed today"); return
    close = datetime.fromisoformat(f"{d}T{cal[0]['close']}").replace(tzinfo=ET)
    t0 = datetime.fromisoformat(f"{d}T{a}").replace(tzinfo=ET)
    t1 = min(datetime.fromisoformat(f"{d}T{b}").replace(tzinfo=ET), close + timedelta(minutes=1))
    if fb.now() >= t1: print("segment already over"); return
    ob.sleep_until(max(t0, fb.now()))
    names = fb.MODEL_NAMES
    px = ob.last_price(names); px_at = fb.now()
    out = os.environ.get("REC_OUT", f"quotes_{d}_{a.replace(':', '')}.csv.gz")
    last, n_rows, n_req, polls = {}, 0, 0, 0
    since = {}
    with gzip.open(out, "wt", newline="") as fh:
        w = csv.writer(fh); w.writerow(["poll", "symbol", "qt", "bp", "ap", "bs", "as"])
        while fb.now() < t1:
            start = fb.now(); req_this = 0
            if (start - px_at).total_seconds() > 1800:
                px.update(ob.last_price(names)); px_at = start
            for n in names:
                p0 = px.get(n)
                if not p0: continue
                pct, days = (0.02, 2) if fb.is_index(n) else (0.10, 16)
                tok = None
                while True:
                    p = dict(feed="indicative", limit=1000, expiration_date_gte=d.isoformat(),
                             expiration_date_lte=(d + timedelta(days=days)).isoformat(),
                             strike_price_gte=f"{p0 * (1 - pct):.2f}", strike_price_lte=f"{p0 * (1 + pct):.2f}")
                    if n in since: p["updated_since"] = since[n]
                    if tok: p["page_token"] = tok
                    try:
                        js = fb.get(DATA, f"/v1beta1/options/snapshots/{n}", **p)
                    except Exception as e:
                        print(f"{start:%H:%M} {n}: {e}"); time.sleep(5); break
                    req_this += 1
                    for sym, snap in (js.get("snapshots") or {}).items():
                        q = snap.get("latestQuote") or {}
                        row = (q.get("t"), q.get("bp"), q.get("ap"), q.get("bs"), q.get("as"))
                        if not row[0] or last.get(sym) == row: continue
                        last[sym] = row; n_rows += 1
                        w.writerow([start.strftime("%H:%M:%S"), sym, *row])
                    tok = js.get("next_page_token")
                    if not tok: break
                    if req_this >= MAX_REQ_MIN: break
                since[n] = (start - timedelta(seconds=5)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if req_this >= MAX_REQ_MIN: break
            n_req += req_this; polls += 1
            if polls % 15 == 1:
                print(f"{start:%H:%M} poll {polls}: {req_this} requests, {n_rows:,} quote rows so far, {len(last):,} contracts", flush=True)
            nxt = start.replace(second=0, microsecond=0) + timedelta(minutes=1)
            if fb.now() < nxt: time.sleep((nxt - fb.now()).total_seconds())
    print(f"done: {polls} polls, {n_req} requests, {n_rows:,} rows, {len(last):,} contracts -> {out} "
          f"({os.path.getsize(out) / 1e6:.1f} MB)")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "09:29-12:45")
