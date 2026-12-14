#!/usr/bin/env python3.12
"""Kite intraday ingest via the Azure broker — replaces the Yahoo capture.

Reads the Function URL and market-data key from api.db, pulls exchange-grade
candles from /api/historical, and writes them into the same bars table with
source='kite'. Yahoo stays as the fallback path when the token has expired.

    python3.12 kite-intraday-ingest.py --days 5
    python3.12 kite-intraday-ingest.py --backfill 100
    python3.12 kite-intraday-ingest.py --check
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, "/var/www/stock-analyses")
import settings_store  # noqa: E402

DB = "/mnt/disk2/ohlcv/intraday.db"
SYMBOLS_FILE = os.path.expanduser("~/.hermes/state/intraday-symbols.txt")
LABEL = {"minute": "1m", "5minute": "5m", "15minute": "15m"}
MAX_DAYS = {"minute": 60, "5minute": 100, "15minute": 200}


def config() -> tuple[str, str]:
    base = (settings_store.get("kite.func_url") or "").rstrip("/")
    key = settings_store.get("kite.func_key") or ""
    return base, key


def symbols() -> list[str]:
    if not os.path.exists(SYMBOLS_FILE):
        return []
    with open(SYMBOLS_FILE) as fh:
        return [l.strip().upper() for l in fh if l.strip()]


def fetch(base: str, key: str, symbol: str, interval: str, days: int):
    url = "%s/api/historical?symbol=%s&interval=%s&days=%d" % (
        base, urllib.parse.quote(symbol), interval, days)
    req = urllib.request.Request(url, headers={"X-Api-Key": key})
    with urllib.request.urlopen(req, timeout=45) as resp:
        return json.loads(resp.read())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--days", type=int, default=5)
    ap.add_argument("--backfill", type=int)
    ap.add_argument("--interval", default="5minute", choices=sorted(MAX_DAYS))
    ap.add_argument("--limit", type=int)
    ap.add_argument("--symbols", help="comma-separated list instead of the universe file")
    ap.add_argument("--pause", type=float, default=0.25)
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()

    base, key = config()
    if not base or not key:
        print("kite.func_url or kite.func_key missing in settings", file=sys.stderr)
        return 2

    if a.check:
        try:
            req = urllib.request.Request(base + "/api/status", headers={"X-Api-Key": key})
            with urllib.request.urlopen(req, timeout=20) as resp:
                doc = json.loads(resp.read())
            print("status: token_present=%s set_at=%s" % (doc.get("token_present"), doc.get("set_at")))
            return 0 if doc.get("token_present") else 3
        except Exception as exc:                        # noqa: BLE001
            print("status check failed: %s" % exc, file=sys.stderr)
            return 2

    days = min(a.backfill or a.days, MAX_DAYS[a.interval])
    label = LABEL[a.interval]
    syms = ([s.strip().upper() for s in a.symbols.split(",") if s.strip()]
            if a.symbols else symbols())
    if a.limit:
        syms = syms[:a.limit]

    con = sqlite3.connect(a.db, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    stored = ok = failed = 0
    for i, sym in enumerate(syms, 1):
        try:
            doc = fetch(base, key, sym, a.interval, days)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                print("token expired: open %s/api/login" % base, file=sys.stderr)
                return 4
            failed += 1
            continue
        except Exception:                               # noqa: BLE001
            failed += 1
            continue

        rows = []
        for c in doc.get("candles", []):
            # Kite returns IST ISO strings; the table stores UTC so both sources
            # sort and filter identically.
            ts = datetime.fromisoformat(str(c["date"])).astimezone(timezone.utc)
            rows.append((sym, label, ts.isoformat(timespec="seconds"), float(c["open"]),
                         float(c["high"]), float(c["low"]), float(c["close"]),
                         int(c.get("volume") or 0), "kite"))
        if rows:
            con.executemany("INSERT OR REPLACE INTO bars "
                            "(symbol, interval, ts, open, high, low, close, volume, source) "
                            "VALUES (?,?,?,?,?,?,?,?,?)", rows)
            con.commit()
            stored += len(rows)
            ok += 1
        time.sleep(a.pause)
        if i % 25 == 0:
            print("  %d/%d symbols, %s bars" % (i, len(syms), f"{stored:,}"))

    lo, hi = con.execute("SELECT MIN(ts), MAX(ts) FROM bars WHERE source='kite'").fetchone()
    print("kite: ok %d, failed %d | bars %s | %s to %s | %.1f MB" % (
        ok, failed, f"{stored:,}", lo, hi, os.path.getsize(a.db) / 1e6))
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
