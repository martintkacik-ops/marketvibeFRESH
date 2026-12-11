#!/usr/bin/env python3
"""Official regular-session close, straight from Yahoo's quote endpoint (the way Wickline does it).

Yahoo's v7/finance/quote keeps regularMarketPrice / regularMarketChangePercent frozen at the
regular session's FINAL value after the close, while after-hours moves live in separate
postMarket* fields.  So after 4:00 PM ET this gives the official close and the official day %,
even though the live stream only carries after-hours ticks.

What it does (all optional steps are skipped safely if their file is missing):
  1. Reads the tickers the page uses (index.html), plus extra_tickers.txt and the tickers in
     data/snapshot.json.
  2. Gets a Yahoo session cookie + "crumb", then asks for quotes 200 symbols at a time.
  3. Keeps only stocks and ETFs whose market is NOT in its regular session right now
     (during the session the live stream is the source of truth).
  4. Writes data/official_close.json  -> read by the page (data.js tables + top bar).
  5. Patches 'daily' and 'last' in data/snapshot.json for those tickers (Indices tab on every device).

If Yahoo fails or returns too little, nothing is changed and the old files stay.

Usage:  python scripts/fetch_close_v1.py --html index.html --out data/official_close.json --snapshot data/snapshot.json
"""
import argparse, json, math, os, re, sys, time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

# Same browser-like User-Agent Wickline uses; hosts can be overridden for testing.
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/130.0 Safari/537.36")
FC_URL = os.environ.get("YF_FC", "https://fc.yahoo.com")
Q_URL = os.environ.get("YF_Q", "https://query1.finance.yahoo.com")
FIELDS = ",".join([
    "regularMarketPrice", "regularMarketChangePercent", "regularMarketPreviousClose", "regularMarketTime",
    "marketState", "quoteType", "postMarketChangePercent", "preMarketChangePercent",
])
BATCH = 200
KEEP_TYPES = {"EQUITY", "ETF"}          # indices, futures, yields etc. keep their existing handling
ET = ZoneInfo("America/New_York")


# ---------- which tickers ----------
def page_symbols(html_path):
    """Tickers + label->Yahoo map from the page, the same way fetch_yf does it."""
    html = Path(html_path).read_text(encoding="utf-8")
    tables = set(re.findall(r"\['([A-Z][A-Z0-9.\-]*)','", html))
    m = re.search(r"const QMAP=(\{.*?\});", html, re.S)
    qmap = json.loads(m.group(1)) if m else {}
    return tables, qmap


def extra_tickers(folder):
    f = Path(folder) / "extra_tickers.txt"
    if not f.exists():
        return set()
    words = re.split(r"[\s,]+", re.sub(r"#.*", "", f.read_text()))
    return {w.upper().lstrip("$") for w in words if re.fullmatch(r"\$?[A-Za-z0-9.\-^=]{1,10}", w)}


def to_yahoo(sym):
    return sym.replace(".", "-")  # BRK.B -> BRK-B


# ---------- Yahoo session (cookie + crumb), as in Wickline's getYahooSession ----------
class Yahoo:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA
        self.crumb = None

    def session(self):
        r = self.s.get(FC_URL, allow_redirects=False, timeout=10)   # sets the cookie (a 404 is normal)
        if not self.s.cookies:
            raise RuntimeError("No Yahoo session cookie")
        c = self.s.get(f"{Q_URL}/v1/test/getcrumb", timeout=10)
        crumb = c.text.strip()
        if not c.ok or not crumb or len(crumb) > 40 or re.search(r"[<{\s]", crumb):
            raise RuntimeError("No Yahoo crumb")
        self.crumb = crumb

    def quote_batch(self, symbols, retry=True):
        if not self.crumb:
            self.session()
        r = self.s.get(f"{Q_URL}/v7/finance/quote",
                       params={"symbols": ",".join(symbols), "fields": FIELDS, "crumb": self.crumb}, timeout=15)
        if r.status_code in (401, 403) and retry:
            self.s.cookies.clear()
            self.session()
            return self.quote_batch(symbols, retry=False)
        r.raise_for_status()
        return (r.json().get("quoteResponse") or {}).get("result") or []


def fetch_quotes(symbols):
    y = Yahoo()
    out, failed = {}, 0
    syms = sorted(symbols)
    for i in range(0, len(syms), BATCH):
        batch = syms[i:i + BATCH]
        try:
            for q in y.quote_batch(batch):
                out[q.get("symbol")] = q
        except Exception as e:          # leave this batch out, keep going
            failed += 1
            print(f"  batch {i // BATCH + 1} failed: {e}")
        time.sleep(0.3)
    return out, failed


# ---------- shaping ----------
def fin(v):
    return isinstance(v, (int, float)) and math.isfinite(v)


def shape(quotes):
    """symbol -> compact official-close entry; only stocks/ETFs whose regular session is over."""
    res = {}
    for sym, q in quotes.items():
        if q.get("quoteType") not in KEEP_TYPES:
            continue
        st = q.get("marketState") or ""
        if st == "REGULAR":                       # live stream handles it while the session is open
            continue
        p, c = q.get("regularMarketPrice"), q.get("regularMarketChangePercent")
        if not (fin(p) and fin(c) and p > 0):
            continue
        e = {"p": round(p, 4), "c": round(c, 2), "st": st}
        if fin(q.get("regularMarketPreviousClose")):
            e["pc"] = round(q["regularMarketPreviousClose"], 4)
        if fin(q.get("regularMarketTime")):
            e["rt"] = int(q["regularMarketTime"])
        ext = q.get("postMarketChangePercent") if st.startswith("POST") else q.get("preMarketChangePercent")
        if fin(ext) and st != "CLOSED":
            e["x"] = round(ext, 2)                # extended-hours % (kept for later; the page ignores it today)
        res[sym] = e
    return res


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, separators=(",", ":"), allow_nan=False), encoding="utf-8")
    tmp.replace(path)


def patch_snapshot(path, official, qmap):
    """Set daily + last for each snapshot row whose ticker is in `official`. Returns rows changed."""
    path = Path(path)
    if not path.exists():
        print("  snapshot not found, skipped:", path)
        return 0
    snap = json.loads(path.read_text(encoding="utf-8"))
    n = 0
    for rows in (snap.get("groups") or {}).values():
        for r in rows or []:
            t = r.get("ticker") if isinstance(r, dict) else None
            if not t:
                continue
            e = official.get(to_yahoo(qmap.get(t, t)))
            if e:
                r["daily"] = e["c"]
                if "last" in r:
                    r["last"] = e["p"]
                n += 1
    if n:
        write_json(path, snap)
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--html", default="index.html")
    ap.add_argument("--out", default="data/official_close.json")
    ap.add_argument("--snapshot", default="data/snapshot.json")
    a = ap.parse_args()

    tables, qmap = page_symbols(a.html)
    syms = set(tables) | set(qmap.values()) | extra_tickers(Path(a.html).parent)
    sp = Path(a.snapshot)
    if sp.exists():
        try:
            for rows in (json.loads(sp.read_text(encoding="utf-8")).get("groups") or {}).values():
                for r in rows or []:
                    if isinstance(r, dict) and r.get("ticker"):
                        syms.add(qmap.get(r["ticker"], r["ticker"]))
        except Exception as e:
            print("  could not read snapshot tickers:", e)
    syms = {to_yahoo(s) for s in syms if s and not s.startswith("^") and "=" not in s}   # indices/futures aren't used
    print(f"Asking Yahoo for {len(syms)} symbols ...")
    quotes, failed = fetch_quotes(syms)
    if len(quotes) < 0.5 * len(syms) or "SPY" not in quotes:
        print(f"Only {len(quotes)} of {len(syms)} quotes came back - keeping the old files.")
        return 0                                        # not an error: the old files stay
    official = shape(quotes)
    if not official:
        print("Markets are in their regular session (or closed with no data) - nothing to write.")
        return 0
    now = datetime.now(ET)
    write_json(a.out, {"t": int(time.time() * 1000), "asOf": now.strftime("%Y-%m-%d %H:%M"), "q": official})
    print(f"Wrote {a.out}: {len(official)} stocks/ETFs")
    print(f"Patched {patch_snapshot(a.snapshot, official, qmap)} rows in {a.snapshot}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
