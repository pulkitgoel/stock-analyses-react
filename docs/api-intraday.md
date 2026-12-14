# Intraday 5-minute API

Public, read-only, served from `/mnt/disk2/ohlcv/intraday.db`.

**Primary source: Kite Connect, through the Azure broker.**
**Fallback: Yahoo capture**, used only for symbols the broker cannot serve or when
the daily token has expired.

This is the difference between a prototype and something usable: Kite bars are
exchange-sourced, session-complete, unrevised, and carry real volume. Yahoo was
a stopgap; it is now the safety net.

## Today's session is served live

The archive holds completed sessions, captured at 15:50. Before that, a request
for today used to return 404 — which made a live pipeline impossible: the market
status said open, the quote was current, and there were no bars to confirm a
breakout.

Now, when the requested date is today and the archive has nothing, the endpoint
fetches the session on demand:

1. **Kite** through the Azure function (`interval=5minute`), exchange bars
2. **Yahoo** five-minute chart as the fallback, roughly fifteen minutes behind

The response carries only machine-readable provenance — no prose that can go
stale:

```json
"provenance": {
  "served_by": "yahoo",
  "exchange_sourced": false,
  "delayed_minutes": 15,
  "archive_bars": 0,
  "sources_present": ["yahoo"],
  "upstreams": {
    "kite":  {"attempted": true, "bars": 0,  "status": "no_current_session_bars", "error": null},
    "yahoo": {"attempted": true, "bars": 28, "status": "ok", "error": null}
  },
  "timezone": "bar ts is UTC; IST is UTC+05:30"
}
```

`served_by` is `archive`, `kite` or `yahoo`. `kite.status` is one of `ok`,
`no_current_session_bars`, `not_configured`, `error` or `not_tried`;
`yahoo.status` is `ok`, `empty`, `error` or `not_tried`. A caller can branch on
those values without parsing a sentence. For a stored session the block reads
`served_by: archive`, `exchange_sourced: true`, `archive_bars: 2`.

```json
{"symbol": "RELIANCE", "live": true, "count": 19,
 "source": "Yahoo chart API (live, ~15 min delayed)",
 "bars": [{"ts": "2026-12-14T03:45:00+00:00", "open": 1286.1, "close": 1281.5, ...}]}
```

Verified mid-session on 14 December: RELIANCE returned 19 bars from 09:15 IST,
and the entry timer read the opening range as high ₹1291.50 / low ₹1279.30 with
the 10:35 close at ₹1286.30 — waiting, not triggered.

**The honest difference:** Kite bars are exchange-sourced and complete; Yahoo
bars can lag and occasionally miss one. Read `source` before treating a live bar
as fact.

**Why live still says "delayed":** Kite's five-minute history does not include the
current session — verified on 14 December at 10:50 IST: `interval=5minute&days=5`
returned bars only to 11 Dec 15:25, while `interval=day` already carried 14 Dec.
So during a session the exchange path has nothing to serve and Yahoo is the only
live source, about fifteen minutes behind. That is a property of the broker's
history API, not a token failure; `hint` now says which case applies.

Symbols with an ampersand work when encoded (`M%26M`) and when not.

## Endpoints

| Call | Returns |
|---|---|
| `GET /api/intraday/RELIANCE` | last 500 bars |
| `GET /api/intraday/RELIANCE?date=2026-12-11` | one session |
| `GET /api/intraday/RELIANCE?interval=1m` | 1-minute, where captured |
| `?limit=2000` | cap bars returned |
| `?date=<today>` | **live**: today's bars, fetched on demand |

```json
{
  "symbol": "RELIANCE", "interval": "5m",
  "sources_present": ["kite"],
  "session": "2026-12-11",
  "count": 500,
  "bars": [{"ts": "2026-12-11T09:55:00+00:00", "open": 1284.9, "high": 1285.4,
            "low": 1284.2, "close": 1284.7, "volume": 220171, "source": "kite"}]
}
```

`ts` is **UTC**; IST is UTC+05:30, so the 09:15 IST open is `03:45:00+00:00` and
the last bar of the session is `09:55:00+00:00` (15:25–15:30 IST).

## Coverage

- **611,492 Kite bars** across 127 symbols, **2026-09-04 to 2026-12-11**
- 67 sessions, 75 bars each — a full Indian trading day
- 7,073 Yahoo bars remain where Kite has no instrument token
- **113 MB** on the mounted volume
- Two symbols missing: **INDO-MIM** (no series anywhere yet) and **ORIANA**
  (NSE Emerge, absent from the equity instrument master)

## How it stays current

- **15:50 IST weekdays** — `intraday-capture.sh` runs the Kite ingest, and falls
  back to Yahoo automatically if the Kite call fails or the token has expired
- The job re-reads **five sessions**, so a missed run self-heals
- Writes are `INSERT OR REPLACE` on (symbol, interval, timestamp): a re-run never
  duplicates a bar, and a Kite row **replaces** the Yahoo row it supersedes
- Yahoo's zero-volume 15:30 stub bars were deleted; the session now ends on the
  real 15:25 bar

## Token expiry

Kite tokens die around **06:00 IST**. A watchdog (`kite-token-check.py`) runs at
**08:30 IST** on weekdays and stays silent when the token is healthy. When it is
not, you get one message with the renewal link:
`https://kite-data-auedd3deb5abe8d3.westus3-01.azurewebsites.net/api/login`.
During that window the API keeps serving — depth drops out and capture falls back
to Yahoo, so nothing breaks, it just gets thinner.

## What is still not available

- **Depth** in the bar series — that lives on `/api/live`, and only during a session
- **Ticks** — Kite's WebSocket would give them; not wired yet
- **Redistribution rights** — Kite data is for personal use, not for republishing
  or for pricing orders on someone else's behalf
