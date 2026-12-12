# Intraday 5-minute API

Public, read-only, served from `/mnt/disk2/ohlcv/intraday.db`.

**Primary source: Kite Connect, through the Azure broker.**
**Fallback: Yahoo capture**, used only for symbols the broker cannot serve or when
the daily token has expired.

This is the difference between a prototype and something usable: Kite bars are
exchange-sourced, session-complete, unrevised, and carry real volume. Yahoo was
a stopgap; it is now the safety net.

## Endpoints

| Call | Returns |
|---|---|
| `GET /api/intraday/RELIANCE` | last 500 bars |
| `GET /api/intraday/RELIANCE?date=2026-12-11` | one session |
| `GET /api/intraday/RELIANCE?interval=1m` | 1-minute, where captured |
| `?limit=2000` | cap bars returned |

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
