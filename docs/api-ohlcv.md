# Daily OHLCV API

Public, unauthenticated, read-only. Served by `vault-notify` from
`/var/www/stock-analyses/data/ohlcv.db` (SQLite, WAL).

**Source: NSE bhavcopy, `sec_bhavdata_full_<DDMMYYYY>.csv` — the exchange's own
end-of-day file.** Not Yahoo, not a vendor. One file per session, authoritative,
and it carries delivery data that no aggregator gives you for free.

Ingested by `~/.hermes/scripts/ohlcv-ingest.py`:
- backfill from 1 January 2023
- every weekday at **18:45 IST** (cron `67be50687d51`, script-only, no model),
  re-reading the last three sessions so a missed run or a late-published file
  self-heals

## Ranges are not silently truncated

`?from=` / `?to=` return the whole window. Without an explicit `?limit=`, a range
query is capped at 5,000 rows, not the 120 used for a bare latest request — asking
for 2024 and receiving June 2026 would misreport coverage.

Verified: `?from=2026-12-01&to=2026-12-11` returns exactly 9 sessions.

## Today's session, before the bhavcopy lands

`GET /api/ohlcv/RELIANCE/today` returns Kite's daily candle for the **running
session**: open, high, low, close-so-far and volume, with `partial: true` while
the market is open.

```json
{"date": "2026-12-14", "open": 1285.5, "high": 1294.1, "low": 1276.8,
 "close": 1278.1, "volume": 6007347, "partial": true,
 "delivery_qty": null, "delivery_pct": null, "delivery_available": false,
 "source": "Kite Connect daily candle (current session)"}
```

Verified at 14:27 IST: the candle matched `/api/live` (last 1278.0, O 1285.5,
H 1294.1, L 1276.8).

**Average price and previous close are filled separately.** Kite's daily candle
has no average price; its quote does (`average_price`, the intraday VWAP), and
when that is unavailable the endpoint computes the session VWAP from NSE's traded
value divided by volume — `avg_price_source` says which was used (verified
₹1,283.50 on 14 Dec).

`prev_close` is the previous session's close. Note that Kite's quote
`ohlc.close` is the **previous** day's close, not the running one — the running
close is `last_price`, which is the candle's close here.

**What Kite cannot give:** delivery quantity or percentage. Those exist only in
the exchange's end-of-day bhavcopy — the broker publishes no delivery data at
all, and the same is true of trade count, turnover and average price. So the
current session has OHLCV from Kite and delivery null until the 18:45 ingest
fills the completed row.

**After the close the bhavcopy outranks the broker candle.** Kite's daily candle
freezes at the closing bell rather than settling: on 14 December it read 1281.90
against NSE's 1283.70, with 4.7% of the volume missing, and it did not move for
a minute while `as_of` advanced. So once the exchange file is ingested, `/today`
returns the completed bhavcopy row instead — `complete: true`, `partial: false`,
delivery populated, source `NSE bhavcopy (completed session)`.

Two endpoints, one contract: `/today` for a live partial bar before the file
lands, `/latest` and range queries for completed sessions with delivery.

## Special sessions are ingested too

Budget Saturdays (1 Feb 2025, 1 Feb 2026) and Muhurat (8 Nov 2026) are real
sessions with real bhavcopy files. The ingester used to skip every weekend
unconditionally; it now keeps a `SPECIAL_SESSIONS` set and `--date` always tries.
Backfilled: 2,732 rows for 2025-02-01, 3,078 for 2026-02-01, 3,474 for 2026-11-08.

Verified in the series: RELIANCE 6 Nov ₹1,320.00 → **8 Nov ₹1,324.00** → 9 Nov
₹1,324.40.

Default response is now **300 bars** (enough for a 200-day average); a range
query returns the whole window.

## Sync health

`--verify` exits **2** and prints `STALE: newest bar is <date>, N days old` when
the newest bar is three or more days behind. That is normal before the evening
publish — a 13:20 run during a Monday session reports stale because the exchange
has not written today's file yet — and the 18:45 job is the one that lands it.

## Why this source

Three free paths exist. This API deliberately uses only the first.

| Path | Verdict |
|---|---|
| **NSE bhavcopy (used)** | Authoritative and complete: OHLC, last, previous close, average price, volume, turnover, trades, delivery quantity and delivery percentage. One file per session, free, no key. |
| NSE MCP history | Convenient, three months per call, paginates — but no delivery data and slower to bulk-load. Good for a quick check, not for the store of record. |
| Yahoo bars | Unofficial and adjusted; no delivery; occasional missing or duplicated bars. Acceptable for scanner breadth across thousands of names, never mixed into this database. |

Every response carries this in a `sources` block, so a consumer sees the choice
without reading documentation:

```json
"sources": {
  "primary": "NSE bhavcopy (sec_bhavdata_full)",
  "url": "https://archives.nseindia.com/products/content/sec_bhavdata_full_<DDMMYYYY>.csv",
  "why": "...",
  "alternatives_not_used": {"nse_mcp": "...", "yahoo": "..."},
  "refresh": "Backfilled from 2023-01-02; weekdays at 18:45 IST, re-reading the last three sessions."
}
```

## Endpoints

| Call | Returns |
|---|---|
| `GET /api/ohlcv/RELIANCE` | last 120 sessions, oldest first |
| `GET /api/ohlcv/RELIANCE?from=2026-01-01&to=2026-12-10` | a date range |
| `GET /api/ohlcv/RELIANCE/latest` | the single most recent bar |
| `GET /api/ohlcv?symbols=TCS,INFY&from=2026-11-01` | up to 25 symbols per call |
| `?limit=500` | cap bars returned (default 120, max 5000) |
| `?series=EQ` | restrict to one series (EQ, BE, BZ) |

Ranges are inclusive. `from`/`to` accept `YYYY-MM-DD`.

### Single symbol

```json
{
  "symbol": "MEESHO",
  "source": "NSE bhavcopy (sec_bhavdata_full)",
  "from": "2026-12-10",
  "to": "2026-12-10",
  "count": 1,
  "bars": [
    {
      "date": "2026-12-10",
      "open": 271.0, "high": 271.0, "low": 262.35, "close": 264.75,
      "last_price": 265.4, "prev_close": 274.15, "avg_price": 266.36,
      "volume": 10373721, "turnover_lacs": 27631.73, "trades": 98383,
      "delivery_qty": 5066088, "delivery_pct": 48.84, "series": "EQ"
    }
  ]
}
```

### Several symbols

```json
{"source": "NSE bhavcopy (sec_bhavdata_full)", "count": 240,
 "data": {"TCS": [...], "INFY": [...]}}
```

## Field notes

- **`close`** is the exchange closing price; **`last_price`** is the last traded
  price, which can differ when the close is a weighted or adjusted print.
- **`avg_price`** is the day's traded average — useful as a slippage proxy:
  compare it with the close for the stock and turnover bucket you trade.
- **`prev_close`** is the exchange's adjusted previous close, so splits and
  bonuses do not show as fake gaps.
- **`delivery_pct`** is delivery quantity over traded quantity. Baseline for
  large caps is about 37%; sustained readings above 45% mean positions are being
  taken rather than flipped.
- **`turnover_lacs`** is in lakhs of rupees, as published. Multiply by 100,000
  for rupees.
- Rows are stored for every series. An index symbol will not appear — bhavcopy
  is single stocks only; use the index close file for indices.

## Coverage

- Backfilled from **2023-01-02**
- About **3,500 rows per session**, roughly 4,000 symbols across all series
- On a non-trading day NSE serves the **previous session's file** rather than 404, so rows dedupe onto their real date and a holiday never creates a duplicate. Verified: requesting 14 Sep 2026 returns the 11 Sep file, while 15 Sep returns its own.
- Grows by one session per weekday; the database replaces rows rather than
  duplicating them, so re-running a date is safe

## Limits

Bhavcopy is end-of-day. There is no intraday bar, no live quote and no order
book here. For intraday, the honest answer remains a broker API.
