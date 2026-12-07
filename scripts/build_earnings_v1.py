#!/usr/bin/env python3
"""Build data/earnings.json: upcoming (and just-reported) earnings for the S&P 500 + your extra tickers.

Feeds the Earnings tab of the Calendar pop-up. Run from the repo root:
    python scripts/build_earnings_v1.py [--out data/earnings.json] [--days-back 2] [--days-ahead 14]

How it gets the data (it tries these in order and stops at the first that works):
  1. yfinance's earnings calendar (yf.Calendars): one request per day, with before-open / after-close
     timing, EPS estimate and, for companies that already reported, the actual EPS.
  2. Fallback: per-stock "calendar" from yfinance (date + EPS estimate only, no timing, no actual).
If both fail, the old earnings.json is left untouched, so the page keeps showing the last good data.

File format (compact on purpose):
  {"asOf": "...Z", "days": {"2026-12-09": [["ORCL","Oracle Corp.","a",1.47,null,512.3], ...]}}
  each row = [ticker, company, session, EPS estimate, EPS actual, market cap in $B]
  session: "b" = before open, "a" = after close, "u" = time not supplied
"""
import argparse
import json
import math
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


# ---------------------------------------------------------------- universe
def load_universe(map_path, extra_path):
    """ticker -> company name, for the S&P 500 (from data/sp500_map.json, else Wikipedia) + extra_tickers.txt"""
    uni = {}
    try:
        for r in json.load(open(map_path, encoding="utf-8"))["stocks"]:
            uni[r[0]] = r[1]
    except Exception as e:
        print(f"  no usable {map_path} ({e}); reading the S&P 500 list from Wikipedia instead")
        try:
            from build_sp500_map_v1 import read_constituents
            for r in read_constituents():
                uni[r["t"]] = r["name"]
        except Exception as e2:
            print("  could not read the S&P 500 list either:", e2)
    try:
        for line in open(extra_path, encoding="utf-8"):
            line = line.split("#")[0]
            for t in re.split(r"[\s,;]+", line.strip()):
                t = t.upper().replace(".", "-")
                if t and t not in uni:
                    uni[t] = t
    except FileNotFoundError:
        pass
    return uni


# ---------------------------------------------------------------- helpers
def num(x):
    try:
        v = float(x)
        return None if math.isnan(v) or math.isinf(v) else v
    except (TypeError, ValueError):
        return None


def pick(cols, *needles):
    """first column whose lower-cased name contains any of the needles (tolerates small naming changes)"""
    for n in needles:
        for c in cols:
            if n in str(c).lower():
                return c
    return None


def session_from(timing, ts):
    t = str(timing or "").strip().upper()
    if t.startswith("BMO") or "BEFORE" in t:
        return "b"
    if t.startswith("AMC") or "AFTER" in t:
        return "a"
    if t and t not in ("NAN", "NONE", "NAT"):  # a label such as TAS / TNS / DMH = time not supplied or during market hours
        return "u"
    try:  # no label at all: infer from the time of day (New York)
        if ts.hour == 0 and ts.minute == 0:  # a bare date (midnight) carries no time information
            return "u"
        h = ts.tz_convert("America/New_York").hour if getattr(ts, "tzinfo", None) else ts.hour
        if h and h < 10:
            return "b"
        if h and h >= 16:
            return "a"
    except Exception:
        pass
    return "u"


# ---------------------------------------------------------------- source 1: yf.Calendars
def fetch_calendars(start, end, uni):
    import yfinance as yf
    cal = yf.Calendars()
    days, calls, errors = {}, 0, 0
    d = start
    while d <= end:
        if d.weekday() < 5:
            offset = 0
            while offset <= 1500:
                df, tries = None, 0
                while tries < 2 and df is None:
                    try:
                        calls += 1
                        df = cal.get_earnings_calendar(start=d.isoformat(), end=(d + timedelta(days=1)).isoformat(),
                                                       filter_most_active=False, limit=100, offset=offset)
                    except TypeError:  # older/newer signature without some keyword
                        df = cal.get_earnings_calendar(start=d.isoformat(), end=(d + timedelta(days=1)).isoformat(),
                                                       limit=100, offset=offset)
                    except Exception as e:
                        tries += 1
                        errors += 1
                        print(f"  {d} offset {offset}: {type(e).__name__}: {str(e)[:80]}")
                        time.sleep(1.5)
                if df is None or len(df) == 0:
                    break
                df = df.reset_index()
                if offset == 0 and d == start:
                    print("  calendar columns:", list(df.columns))
                cols = list(df.columns)
                c_sym = pick(cols, "symbol", "ticker")
                c_name = pick(cols, "company", "name")
                c_cap = pick(cols, "marketcap", "market cap")
                c_time = pick(cols, "timing")
                c_when = pick(cols, "event start", "start date", "date")
                c_est = pick(cols, "eps estimate", "estimate")
                c_act = pick(cols, "reported eps", "actual")
                if not c_sym:
                    raise RuntimeError("calendar has no symbol column")
                for _, r in df.iterrows():
                    sym = str(r[c_sym]).upper().replace(".", "-")
                    if sym not in uni:
                        continue
                    ts = r[c_when] if c_when else None
                    try:
                        day = ts.date().isoformat() if hasattr(ts, "date") else d.isoformat()
                    except Exception:
                        day = d.isoformat()
                    cap = num(r[c_cap]) if c_cap else None
                    days.setdefault(day, {})[sym] = [
                        sym,
                        (str(r[c_name]).strip() if c_name and str(r[c_name]) not in ("nan", "None") else uni[sym]),
                        session_from(r[c_time] if c_time else None, ts),
                        num(r[c_est]) if c_est else None,
                        num(r[c_act]) if c_act else None,
                        round(cap / 1e9, 1) if cap else None,
                    ]
                if len(df) < 100:
                    break
                offset += 100
        d += timedelta(days=1)
    ok = calls - errors
    return {k: list(v.values()) for k, v in days.items()}, ok, errors


# ---------------------------------------------------------------- source 2: per-stock calendar (fallback)
def fetch_per_stock(start, end, uni, budget_s=600):
    import yfinance as yf
    from concurrent.futures import ThreadPoolExecutor, as_completed
    days, ok, errors = {}, 0, 0
    deadline = time.time() + budget_s

    def one(sym):
        c = yf.Ticker(sym).calendar
        if hasattr(c, "to_dict") and not isinstance(c, dict):  # very old yfinance returned a DataFrame
            c = c.to_dict()
        ed = c.get("Earnings Date") if isinstance(c, dict) else None
        if ed is None:
            return []
        if not isinstance(ed, (list, tuple)):
            ed = [ed]
        est = num(c.get("Earnings Average")) if isinstance(c, dict) else None
        return [(getattr(x, "date", lambda: x)() if hasattr(x, "date") else x, est) for x in ed[:1]]

    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(one, s): s for s in uni}
        for f in as_completed(futs):
            sym = futs[f]
            try:
                for dt, est in f.result():
                    if isinstance(dt, date) and start <= dt <= end:
                        days.setdefault(dt.isoformat(), []).append([sym, uni[sym], "u", est, None, None])
                ok += 1
            except Exception:
                errors += 1
            if time.time() > deadline:
                for g in futs:
                    g.cancel()
                print("  time budget used up")
                break
    return days, ok, errors


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data/earnings.json")
    ap.add_argument("--map", default="data/sp500_map.json")
    ap.add_argument("--extra", default="extra_tickers.txt")
    ap.add_argument("--days-back", type=int, default=2)
    ap.add_argument("--days-ahead", type=int, default=14)
    a = ap.parse_args()

    today = datetime.now(timezone.utc).date()
    start, end = today - timedelta(days=a.days_back), today + timedelta(days=a.days_ahead)
    uni = load_universe(a.map, a.extra)
    if len(uni) < 100:
        print("Universe too small (", len(uni), ") - not touching", a.out)
        return 1
    print(f"{len(uni)} tickers; window {start} .. {end}")

    days, ok, errors, source = {}, 0, 0, "calendars"
    try:
        days, ok, errors = fetch_calendars(start, end, uni)
    except Exception as e:
        print("yf.Calendars failed:", type(e).__name__, str(e)[:120])
        ok = 0
    if ok == 0 or (errors > ok):
        print("Switching to the per-stock fallback (no before/after-market timing, no actual EPS)...")
        source = "per-stock"
        try:
            days, ok, errors = fetch_per_stock(start, end, uni)
        except Exception as e:
            print("fallback failed too:", type(e).__name__, str(e)[:120])
            ok = 0
    if ok == 0:
        print("No earnings data could be fetched - keeping the old file.")
        return 1

    order = {"b": 0, "u": 1, "a": 2}
    for k in days:
        days[k].sort(key=lambda r: (order.get(r[2], 1), -(r[5] or 0), r[0]))
    out = {"asOf": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "source": source,
           "days": dict(sorted(days.items()))}
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    tmp = a.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(out, fh, separators=(",", ":"))
    os.replace(tmp, a.out)
    n = sum(len(v) for v in days.values())
    print(f"Wrote {a.out}: {n} earnings events on {len(days)} days (source: {source})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
