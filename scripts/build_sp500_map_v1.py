#!/usr/bin/env python3
"""Build data/sp500_map.json: every S&P 500 stock with company name, sector, industry and market cap.

Used by the "All 500" heat map on the Home page (tile size = market cap, grouped by sector > industry).
Sector + industry come from Wikipedia's S&P 500 table (GICS names). Market cap comes from Yahoo.
Day % and prices are NOT here - fetch_yf_v5.py puts those in data.js every 30 minutes.

Run from the repo root:  python scripts/build_sp500_map_v1.py [--out data/sp500_map.json]
It skips itself when the file is younger than --max-age-days (default 7), so it is safe to call daily.
If Yahoo fails for a stock, that stock keeps its market cap from the previous file. The old file is
only replaced when at least 400 stocks have a market cap, so a bad run can never blank the map.
"""
import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from io import StringIO

import pandas as pd
import requests

UA = {"User-Agent": "Mozilla/5.0"}
WIKI = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
# Yahoo reports the WHOLE company's market cap for each share class, which would double count.
# Keep one line per company (the one Finviz also shows big).
DROP_DUPLICATE_CLASS = {"GOOG", "FOX", "NWS"}
MIN_VALID = 400


def read_constituents():
    r = requests.get(WIKI, headers=UA, timeout=30)
    r.raise_for_status()
    for t in pd.read_html(StringIO(r.text)):
        if "Symbol" in t.columns and "GICS Sector" in t.columns:
            rows = []
            for _, x in t.iterrows():
                sym = str(x["Symbol"]).strip().replace(".", "-")
                if sym in DROP_DUPLICATE_CLASS:
                    continue
                rows.append({"t": sym,
                             "name": str(x.get("Security", sym)).strip(),
                             "sector": str(x["GICS Sector"]).strip(),
                             "industry": str(x.get("GICS Sub-Industry", "Other")).strip()})
            return rows
    raise RuntimeError("S&P 500 table not found on Wikipedia")


def market_cap_b(sym):
    """Market cap in billions of dollars, or None."""
    import yfinance as yf
    tk = yf.Ticker(sym)
    cap = None
    try:
        fi = tk.fast_info
        cap = getattr(fi, "market_cap", None)
        if cap is None:
            cap = fi["marketCap"]
    except Exception:
        cap = None
    if not cap or not (cap > 0):
        try:
            cap = tk.info.get("marketCap")
        except Exception:
            cap = None
    return round(float(cap) / 1e9, 2) if cap and cap > 0 else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data/sp500_map.json")
    ap.add_argument("--max-age-days", type=float, default=7)
    ap.add_argument("--force", action="store_true", help="rebuild even if the file is fresh")
    ap.add_argument("--time-budget-min", type=float, default=15, help="stop asking Yahoo after this many minutes")
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()

    previous = {}
    if os.path.exists(a.out):
        age_days = (time.time() - os.path.getmtime(a.out)) / 86400
        if age_days < a.max_age_days and not a.force:
            print(f"{a.out} is {age_days:.1f} days old (limit {a.max_age_days}) - nothing to do.")
            return 0
        try:
            old = json.load(open(a.out, encoding="utf-8"))
            previous = {r[0]: r[4] for r in old.get("stocks", []) if r[4]}
        except Exception as e:
            print("  could not read the old file (ignored):", e)

    rows = read_constituents()
    print(f"{len(rows)} S&P 500 companies from Wikipedia; fetching market caps...")

    caps, deadline = {}, time.time() + a.time_budget_min * 60
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        futs = {}
        for r in rows:
            futs[ex.submit(market_cap_b, r["t"])] = r["t"]
        done = 0
        for f in as_completed(futs):
            done += 1
            try:
                caps[futs[f]] = f.result()
            except Exception:
                caps[futs[f]] = None
            if done % 100 == 0:
                print(f"  {done}/{len(rows)}")
            if time.time() > deadline:
                print("  time budget used up - the rest keep their previous market cap")
                for g in futs:
                    g.cancel()
                break

    stocks, reused, missing = [], 0, []
    for r in rows:
        cap = caps.get(r["t"])
        if not cap:
            cap = previous.get(r["t"])
            if cap:
                reused += 1
        if not cap:
            missing.append(r["t"])
            continue
        stocks.append([r["t"], r["name"], r["sector"], r["industry"], cap])

    print(f"{len(stocks)} stocks with a market cap ({reused} reused from the previous file)")
    if missing:
        print("No market cap for:", ", ".join(missing[:25]) + (f" ... (+{len(missing)-25} more)" if len(missing) > 25 else ""))
    if len(stocks) < MIN_VALID:
        print(f"Only {len(stocks)} stocks (need {MIN_VALID}) - keeping the old file.")
        return 1

    out = {"asOf": date.today().isoformat(), "unit": "USD billions", "stocks": stocks}
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    tmp = a.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(out, fh, separators=(",", ":"))
    os.replace(tmp, a.out)
    print(f"Wrote {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
