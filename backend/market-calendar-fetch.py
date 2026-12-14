#!/usr/bin/env python3.12
"""Refresh the trading-holiday calendar from NSE.

Run once a year, and again whenever the exchange issues a circular that changes
a session. The endpoint needs the stealth fetcher: plain requests are redirected
and a normal browser gets an HTTP/2 error.
"""

import argparse
import datetime as dt
import json
import os
import subprocess
import sys

OBSCURA = os.path.expanduser("~/.hermes/bin/obscura")
OUT = "/var/www/stock-analyses/data/market_calendar.json"
URL = "https://www.nseindia.com/api/holiday-master?type=trading"


def fetch(url: str) -> str:
    proc = subprocess.run([OBSCURA, "fetch", url], capture_output=True,
                          text=True, timeout=180)
    out = proc.stdout or ""
    if "<body>" in out:
        return out.split("<body>", 1)[1].split("</body>", 1)[0]
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=OUT)
    args = ap.parse_args()

    raw = fetch(URL)
    try:
        payload = json.loads(raw)
    except ValueError:
        print("could not parse the holiday feed", file=sys.stderr)
        print(raw[:300], file=sys.stderr)
        return 1

    segments = {}
    for seg in ("CM", "FO", "CD", "COM", "IRD"):
        rows = payload.get(seg) or []
        segments[seg] = [
            {"date": r.get("tradingDate"), "weekday": r.get("weekDay"),
             "description": (r.get("description") or "").strip(),
             "morning_session": r.get("morning_session"),
             "evening_session": r.get("evening_session")}
            for r in rows if r.get("tradingDate")
        ]

    doc = {
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": URL,
        "source_note": "NSE trading holidays, fetched through the stealth fetcher",
        "timezone": "Asia/Kolkata",
        "session": {"pre_open": "09:00", "open": "09:15", "close": "15:30",
                    "closing_auction_end": "15:40", "matching_end": "15:45",
                    "transition_end": "15:50", "post_close_end": "16:00"},
        "special_sessions": [
            {"date": "2025-02-01", "open": "09:15", "close": "15:30",
             "note": "Union Budget session (Saturday)"},
            {"date": "2026-02-01", "open": "09:15", "close": "15:30",
             "note": "Union Budget session (Saturday)"},
            {"date": "2026-11-08", "open": "18:15", "close": "19:15",
             "note": "Muhurat trading"},
        ],
        "segments": segments,
    }
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w") as fh:
        json.dump(doc, fh, indent=1)
    print("wrote %s: CM %d holidays, FO %d" %
          (args.out, len(segments["CM"]), len(segments["FO"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
