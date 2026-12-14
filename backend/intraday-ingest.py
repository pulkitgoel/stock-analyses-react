#!/usr/bin/env python3.12
"""Intraday bars for the Nifty 100 plus the watchlist, stored locally.

Source: Yahoo's chart API (unofficial, 5-minute bars for 60 days). This is a
prototype feed — complete sessions, but unofficial, occasionally gapped, with no
depth and no delivery. It is captured daily so our own history outlives Yahoo's
60-day window. When a broker API is connected, swap the fetch for Kite candles;
the table schema does not change.

    python3.12 intraday-ingest.py --build-list          # Nifty 100 + watchlist
    python3.12 intraday-ingest.py --days 5              # incremental
    python3.12 intraday-ingest.py --backfill 60         # first load
    python3.12 intraday-ingest.py --stats
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request

DB = "/mnt/disk2/ohlcv/intraday.db"
SYMBOLS_FILE = os.path.expanduser("~/.hermes/state/intraday-symbols.txt")
WATCHLIST = "/var/www/stock-analyses-react/public/watchlist.json"
NIFTY100 = "https://archives.nseindia.com/content/indices/ind_nifty500list.csv"  # Nifty 500: index membership moves, so capture a wide base
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"

SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
  symbol   TEXT NOT NULL,
  interval TEXT NOT NULL,
  ts       TEXT NOT NULL,          -- UTC ISO instant of the bar's open
  open REAL, high REAL, low REAL, close REAL, volume INTEGER,
  PRIMARY KEY (symbol, interval, ts)
);
CREATE INDEX IF NOT EXISTS idx_bars_symbol_ts ON bars(symbol, ts);
"""


def build_list() -> list[str]:
    syms: list[str] = []
    try:
        raw = urllib.request.urlopen(urllib.request.Request(NIFTY100, headers={"User-Agent": UA}),
                                     timeout=60).read().decode("utf-8-sig", "replace")
        for r in csv.DictReader(io.StringIO(raw)):
            s = (r.get("Symbol") or "").strip().upper()
            if s:
                syms.append(s)
    except Exception as exc:                 # noqa: BLE001
        print("nifty100 fetch failed: %s" % exc, file=sys.stderr)
    try:
        with open(WATCHLIST) as fh:
            doc = json.load(fh)
        for item in doc.get("watchlist", []):
            s = str(item.get("ticker") or "").split(":")[0].strip().upper()
            if s:
                syms.append(s)
    except (OSError, ValueError):
        pass
    seen, out = set(), []
    for s in syms:
        if s not in seen:
            seen.add(s)
            out.append(s)
    os.makedirs(os.path.dirname(SYMBOLS_FILE), exist_ok=True)
    with open(SYMBOLS_FILE, "w") as fh:
        fh.write("\n".join(out) + "\n")
    print("wrote %s (%d symbols)" % (SYMBOLS_FILE, len(out)))
    return out


def symbols() -> list[str]:
    if not os.path.exists(SYMBOLS_FILE):
        return build_list()
    with open(SYMBOLS_FILE) as fh:
        return [l.strip().upper() for l in fh if l.strip()]


def fetch(sym: str, days: int, interval: str = "5m") -> list[tuple]:
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/%s.NS?range=%dd&interval=%s"
           % (sym, days, interval))
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        raw = urllib.request.urlopen(req, timeout=45).read()
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
        print("  %s: %s" % (sym, exc), file=sys.stderr)
        return []
    try:
        doc = json.loads(raw)
        r = doc["chart"]["result"][0]
        ts = r["timestamp"]
        q = r["indicators"]["quote"][0]
    except (ValueError, KeyError, IndexError, TypeError):
        return []
    out = []
    for i, t in enumerate(ts):
        o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        if None in (o, h, l, c):
            continue
        v = q["volume"][i] or 0
        stamp = dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat(timespec="seconds")
        out.append((sym, interval, stamp, float(o), float(h), float(l), float(c), int(v), "yahoo"))
    return out


def connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    con = sqlite3.connect(DB, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.executescript(SCHEMA)
    return con


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--build-list", action="store_true")
    ap.add_argument("--days", type=int, default=5)
    ap.add_argument("--backfill", type=int)
    ap.add_argument("--interval", default="5m")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--pause", type=float, default=0.7)
    ap.add_argument("--stats", action="store_true")
    a = ap.parse_args()

    con = sqlite3.connect(a.db, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)

    if a.stats:
        n = con.execute("SELECT COUNT(*) FROM bars").fetchone()[0]
        s = con.execute("SELECT COUNT(DISTINCT symbol) FROM bars").fetchone()[0]
        lo, hi = con.execute("SELECT MIN(ts), MAX(ts) FROM bars").fetchone()
        print("bars %s | symbols %s | %s to %s | %.1f MB" % (
            f"{n:,}", s, lo, hi, os.path.getsize(a.db) / 1e6))
        return 0

    if a.build_list:
        return 0 if build_list() else 1

    syms = symbols()
    if a.limit:
        syms = syms[:a.limit]
    days = a.backfill or a.days
    stored = fetched = 0
    for i, sym in enumerate(syms, 1):
        rows = fetch(sym, days, a.interval)
        if rows:
            con.executemany("INSERT OR REPLACE INTO bars (symbol, interval, ts, open, high, low, close, volume, source) "
                            "VALUES (?,?,?,?,?,?,?,?,?)", rows)
            con.commit()
            stored += len(rows)
            fetched += 1
        time.sleep(a.pause)
    lo, hi = con.execute("SELECT MIN(ts), MAX(ts) FROM bars").fetchone()
    print("symbols ok %d/%d | bars stored %s | db now %s to %s | %.1f MB" % (
        fetched, len(syms), f"{stored:,}", lo, hi, os.path.getsize(a.db) / 1e6))
    return 0


if __name__ == "__main__":
    sys.exit(main())
