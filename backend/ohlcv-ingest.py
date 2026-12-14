#!/usr/bin/env python3.12
"""Ingest NSE bhavcopy (sec_bhavdata_full) into the local OHLCV database.

One CSV per session, authoritative: OHLC, last price, previous close, average
price, volume, turnover, trades, delivery quantity and delivery percentage.

    python3.12 ohlcv-ingest.py --days 5                 # last 5 sessions
    python3.12 ohlcv-ingest.py --date 2026-12-10        # one session
    python3.12 ohlcv-ingest.py --from 2023-01-01        # backfill to today
    python3.12 ohlcv-ingest.py --from 2026-12-01 --to 2026-12-10
    python3.12 ohlcv-ingest.py --stats                  # what is stored

Holidays return 404 and are skipped silently; a run that stores nothing and
fails nothing exits 0, so it can run unattended every evening.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request

URL = "https://archives.nseindia.com/products/content/sec_bhavdata_full_%s.csv"
DB = "/mnt/disk2/ohlcv/ohlcv.db"   # mounted volume; root has ~4 GB free
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126 Safari/537.36")

SCHEMA = """
CREATE TABLE IF NOT EXISTS ohlcv (
  symbol        TEXT NOT NULL,
  date          TEXT NOT NULL,
  series        TEXT,
  open          REAL, high REAL, low REAL, close REAL,
  last_price    REAL, prev_close REAL, avg_price REAL,
  volume        INTEGER, turnover_lacs REAL, trades INTEGER,
  delivery_qty  INTEGER, delivery_pct REAL,
  PRIMARY KEY (symbol, date)
);
CREATE INDEX IF NOT EXISTS idx_ohlcv_symbol_date ON ohlcv(symbol, date);
"""


def num(v, cast=float):
    v = (v or "").strip()
    if not v or v in ("-", "NA", "N.A."):
        return None
    try:
        return cast(float(v.replace(",", "")))
    except ValueError:
        return None


def fetch(day: dt.date, timeout: int = 90) -> bytes | None:
    url = URL % day.strftime("%d%m%Y")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None                      # holiday or file not published
        raise


def rows(raw: bytes) -> list[tuple]:
    text = raw.decode("utf-8-sig", "replace")
    out = []
    for r in csv.DictReader(io.StringIO(text)):
        sym = (r.get("SYMBOL") or "").strip()
        if not sym:
            continue
        series = (r.get(" SERIES") or r.get("SERIES") or "").strip()
        try:
            date = dt.datetime.strptime((r.get(" DATE1") or r.get("DATE1") or "").strip(),
                                        "%d-%b-%Y").date().isoformat()
        except ValueError:
            continue
        out.append((
            sym, date, series,
            num(r.get(" OPEN_PRICE") or r.get("OPEN_PRICE")),
            num(r.get(" HIGH_PRICE") or r.get("HIGH_PRICE")),
            num(r.get(" LOW_PRICE") or r.get("LOW_PRICE")),
            num(r.get(" CLOSE_PRICE") or r.get("CLOSE_PRICE")),
            num(r.get(" LAST_PRICE") or r.get("LAST_PRICE")),
            num(r.get(" PREV_CLOSE") or r.get("PREV_CLOSE")),
            num(r.get(" AVG_PRICE") or r.get("AVG_PRICE")),
            num(r.get(" TTL_TRD_QNTY") or r.get("TTL_TRD_QNTY"), int),
            num(r.get(" TURNOVER_LACS") or r.get("TURNOVER_LACS")),
            num(r.get(" NO_OF_TRADES") or r.get("NO_OF_TRADES"), int),
            num(r.get(" DELIV_QTY") or r.get("DELIV_QTY"), int),
            num(r.get(" DELIV_PER") or r.get("DELIV_PER")),
        ))
    return out


def connect(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.executescript(SCHEMA)
    return con


def store(con: sqlite3.Connection, data: list[tuple]) -> int:
    con.executemany(
        "INSERT OR REPLACE INTO ohlcv (symbol, date, series, open, high, low, close,"
        " last_price, prev_close, avg_price, volume, turnover_lacs, trades,"
        " delivery_qty, delivery_pct) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", data)
    con.commit()
    return len(data)


SPECIAL_SESSIONS = {"2025-02-01", "2026-02-01", "2026-11-08"}


def sessions(con: sqlite3.Connection) -> list[str]:
    return [r[0] for r in con.execute("SELECT DISTINCT date FROM ohlcv ORDER BY date")]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--date")
    ap.add_argument("--from", dest="start")
    ap.add_argument("--to", dest="end")
    ap.add_argument("--days", type=int)
    ap.add_argument("--pause", type=float, default=0.25)
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--verify", action="store_true",
                    help="after ingesting, exit 2 if the store is 3+ days stale")
    a = ap.parse_args()

    con = connect(a.db)

    if a.stats:
        rows_n = con.execute("SELECT COUNT(*) FROM ohlcv").fetchone()[0]
        syms = con.execute("SELECT COUNT(DISTINCT symbol) FROM ohlcv").fetchone()[0]
        first, last = con.execute("SELECT MIN(date), MAX(date) FROM ohlcv").fetchone()
        print("rows %s | symbols %s | %s to %s | %s" % (
            f"{rows_n:,}", f"{syms:,}", first, last,
            "%.1f MB" % (os.path.getsize(a.db) / 1e6) if os.path.exists(a.db) else ""))
        return 0

    if a.date:
        days = [dt.date.fromisoformat(a.date)]
    elif a.start:
        end = dt.date.fromisoformat(a.end) if a.end else dt.date.today()
        start = dt.date.fromisoformat(a.start)
        days = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    else:
        n = a.days or 5
        today = dt.date.today()
        days = [today - dt.timedelta(days=i) for i in range(n)]

    stored = 0
    fetched = 0
    for day in sorted(days):
        # Weekends normally have no file, but Budget Saturdays and Muhurat are
        # real sessions with real bhavcopy files.
        if day.weekday() >= 5 and day.isoformat() not in SPECIAL_SESSIONS and not a.date:
            continue
        try:
            raw = fetch(day)
        except Exception as exc:             # noqa: BLE001 - keep the run alive
            print("  %s fetch failed: %s" % (day, exc), file=sys.stderr)
            continue
        if raw is None:
            continue
        data = rows(raw)
        if not data:
            continue
        stored += store(con, data)
        fetched += 1
        time.sleep(a.pause)

    first, last = con.execute("SELECT MIN(date), MAX(date) FROM ohlcv").fetchone()
    print("sessions fetched %d | rows stored %s | db now %s to %s | %.1f MB" % (
        fetched, f"{stored:,}", first, last, os.path.getsize(a.db) / 1e6))

    if a.verify:
        # A three-day gap means the ingest is broken, not that the market was shut:
        # the longest exchange holiday is shorter than that.
        lag = (dt.date.today() - dt.date.fromisoformat(last)).days
        if lag >= 3:
            print("STALE: newest bar is %s, %d days old" % (last, lag), file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
