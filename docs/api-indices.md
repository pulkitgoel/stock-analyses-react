# Index data API

Public, read-only, served from `/mnt/disk2/ohlcv/indices.db`.

**Source: NSE's own MCP endpoints, queried live — no crawl, no storage.**
`get_index_snapshot` returns every published index for a date (153 rows with
OHLC, points and percent change, volume, turnover, P/E, P/B and dividend yield);
`get_index_history` returns one index month by month, 12 months per call. A
partial local store remains only as a fallback when the MCP is unreachable.

Not Yahoo. The toolkit's swing scan wants `NIFTY_50.json` from Kite candles and
its Yahoo fallback mis-reads the index symbol; this file is what should be fed to
it instead.

## Endpoints

| Call | Returns |
|---|---|
| `GET /api/indices` | latest session, every index |
| `GET /api/indices?date=2026-12-11` | one session |
| `GET /api/indices?regime=1` | adds the Nifty 50 regime block |
| `GET /api/live/NIFTY%2050` | live index level, 52-week range, 1w/1m/1y change |
| `GET /api/index/NIFTY%2050` | one index, full history (default last 500 sessions) |
| `?from=&to=&limit=` | date range, capped at 3000 bars |

Index names as NSE publishes them: `Nifty 50`, `Nifty Bank`, `Nifty 500`,
`Nifty Midcap 150`, `Nifty Smallcap 250`, `India VIX`. Matching is
case-insensitive, so `NIFTY%2050` and `Nifty%2050` both resolve.

```json
{
  "date": "2026-12-11",
  "count": 169,
  "source": "NSE ind_close_all (official index close file)",
  "indices": [
    {"name": "Nifty 50", "open": 25590.35, "high": 25953.9, "low": 25549.9,
     "close": 25921.8, "points_change": 202.35, "change_pct": 0.79,
     "volume": 295644523, "turnover_cr": 27631.84,
     "pe": 21.11, "pb": 3.18, "div_yield": 1.32}
  ]
}
```

## Regime block

`GET /api/index/NIFTY%2050` returns a computed regime from the stored history:

```json
"regime": {
  "available": true, "bars": 900, "last": 25921.8,
  "sma50": 25480.1, "sma200": 24890.4,
  "above_sma50": true, "above_sma200": true,
  "regime": "uptrend"
}
```

Labels: **uptrend** (above both), **correction** (below 50, above 200),
**downtrend** (below 200), **recovery** (above 50 but still below 200). Needs
200 sessions before it will answer; below that it says so rather than guessing.

## Coverage and refresh

- **Nothing needs to be stored.** `/api/indices` and `/api/index/<name>` query NSE
  on every request; responses carry `source` so you can see which path answered.
- A partial local cache (2022-2024, 11 MB) is kept for the case where NSE's MCP is
  down; it is never the primary answer.
- A nightly job (`1fe3d40226e4`) refreshes that cache. It is a fallback, not a
  requirement — deleting the database and disabling the job would not change any
  response while NSE is up.

## What this is for

- **Market regime filter** for any swing or momentum rule — one look at the
  Nifty against its 50- and 200-day averages
- **Relative strength** — an index series to measure a stock against, instead of
  guessing from memory
- **Valuation context** — P/E, P/B and dividend yield per index, per day, which
  no free screener gives you as a time series

## Limits

- End of day only; live index values come from `/api/live` on the Nifty symbol or
  from the broker
- NSE publishes the file after the close, so the current session is unavailable
  until roughly 19:00 IST
