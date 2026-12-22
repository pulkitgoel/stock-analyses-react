# Intraday 5-minute API

Public, read-only, served from `/mnt/disk2/ohlcv/intraday.db`.

**Primary source: Kite Connect, through the Azure broker.**
**Fallback: Yahoo capture**, used only for symbols the broker cannot serve or when
the daily token has expired.

This is the difference between a prototype and something usable: Kite bars are
exchange-sourced, session-complete, unrevised, and carry real volume. Yahoo was
a stopgap; it is now the safety net.

## Intervals

`5m` is the stored resolution. `15m` is aggregated from it (three bars per bar,
open of the first, high/low across the three, sum of volume) and is marked with
the same per-bar `source`. `1m` is not captured, so it returns 404 with
`error: no_bars` rather than an empty 200.

## Batch requests

A per-symbol loop pays a TLS handshake and a round trip for every stock; a
100-symbol scan spends more time on that than on Kite. The batch form returns up
to 25 symbols in one response:

```
GET /api/intraday?symbols=RELIANCE,TCS,INFY&date=2026-12-14&interval=5m
```

```json
{"date": "2026-12-14", "interval": "5m",
 "requested": 3, "returned": 3, "kite_symbols": 3,
 "series": {"RELIANCE": [ {"ts": "...", "open": 1286.1, "close": 1281.5} ]},
 "meta": {"RELIANCE": {"bars": 36, "served_by": "kite",
                        "exchange_sourced": true, "delayed_minutes": 0,
                        "upstreams": {"kite": {"status": "ok", "attempts": 1}}}},
 "errors": {}}
```

Measured on 14 December: **25 symbols in 18.4 s, all Kite, no errors** — about
0.74 s per symbol, so a hundred symbols take roughly a minute in four requests
instead of 256 seconds in a hundred.

Per-symbol failures land in `errors` with the upstream detail, so a partial batch
is diagnosable rather than just short.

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
| `?symbols=A,B,C` (max 25) | **batch**: one response for many symbols |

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

## Freshness (live sessions)

Every `5m` response — single symbol and batch — carries a session-clock check so
a bar that is merely late can never be mistaken for a bar that will never exist.

Single symbol: top-level `last_completed_candle`, `lag_bars`, `status` and the
full `freshness` object. Batch: the same fields per symbol under `meta.<SYM>`
(and under `errors.<SYM>.freshness` when no bars were returned).

| field | meaning |
|---|---|
| `freshness.last_completed_slot_ist` | newest 5-minute window that has closed (09:15–15:25 IST grid) |
| `freshness.last_candle_ist` | start of the newest candle returned (may be the window still forming) |
| `last_completed_candle` | the candle for the last closed window, or `null` if it is not in yet |
| `lag_bars` | closed windows with no candle after the newest candle we hold |
| `freshness.status` | `current`, `refresh_pending`, `confirmed_no_trade`, `upstream_failure`, `pre_open` |
| `freshness.missing_slots[]` | each closed window without a candle and its own `status` |
| `freshness.future_candles` | windows that have not closed yet — `status: future_candle`, never "missing" |
| `freshness.refresh_queued` | `true` when the request put this symbol on the refresh queue |

Rules:

- **Refresh on lag** — if `lag_bars > 0` the route pulls the symbol from Kite
  immediately (single symbol always; a batch for up to 25 lagging symbols inside a
  7-second deadline) and anything left over is queued ahead of the warm pass.
- **No-trade vs pending** — a closed window with no candle is
  `confirmed_no_trade` only when a pull that finished *after* that window closed
  returned no bar for it. Until then it is `refresh_pending`; if the pull failed it
  is `upstream_failure`. Future windows are `future_candle`, never missing.
- **Stale is never real-time** — `provenance.delayed_minutes` is `null` while
  `lag_bars > 0` (the source delay itself stays in `source_delayed_minutes`).
- **Warm universe** — `~/.hermes/state/intraday-symbols.txt` holds every symbol
  the scanner asks for (916, not the 516 Nifty-500 subset), plus any symbol seen
  today. The warmer refreshes one symbol per 0.32 s (Kite's 3-per-second ceiling),
  yields to live requests, and skips symbols fetched in the last four minutes.

## Request shapes worth knowing

- **No `date` means the latest session only** (75 bars at the close). An undated
  request used to return the last 500 bars across six or seven sessions — the same
  data in a seven-times larger payload, and it mixed sources across days.
- **Batch caps at 25 symbols.** The response says what it dropped:
  `requested_total`, `truncated`, `omitted`.
- **Compression** — if the client sends `Accept-Encoding: gzip`, bodies over 1 KB are
  gzipped (`Content-Encoding: gzip`). A 5-symbol dated batch is ~5 KB gzipped vs 37 KB raw.
- **Concurrency** — the listener backlog is 256. Measured: 20 concurrent 25-symbol
  dated batches ~1.1 s worst case; 100 concurrent `/api/health/data` calls all 200.
  The server is one Python process; avoid firing dozens of undated 500-bar batches
  at once.
