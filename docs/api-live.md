# Live quotes API

`GET /api/live/RELIANCE` — NSE's own quote service, no login, no broker, no
account access. Cached for ten seconds.

- `/api/live/RELIANCE` — one symbol
- `/api/live?symbols=TCS,INFY,MEESHO` — up to 25

Response:

```json
{
  "symbol": "RELIANCE",
  "series": "EQ",
  "last": 1284.7,
  "change": 5.9,
  "change_pct": 0.46,
  "open": 1274.0, "high": 1291.0, "low": 1269.0,
  "prev_close": 1278.8,
  "volume": 13572546,
  "value_cr": 1741.11,
  "week52_high": 1611.8, "week52_low": 1152.2,
  "change_30d_pct": -3.8,
  "as_of": "2026-12-11 16:00:28",
  "served_at": "2026-12-12T17:26:27Z",
  "source": "NSE (exchange quote service, MCP; no login)"
}
```

## What it is, and is not

- **Is:** the exchange's last traded price with the day's OHLC, volume and
  52-week range, plus `as_of` — the timestamp of the print itself, not of our
  request. During a session this updates within seconds.
- **Is not:** tick-level streaming, market depth, or a bar series. For bars use
  `/api/intraday`; for depth there is no free source.

`as_of` is the field to trust. Outside trading hours it will show the last
session's final print — that is correct behaviour, not a stale cache.

## Why not the broker

Kite Connect would give true ticks and depth, but its token is unscoped: it
carries order placement and portfolio read rights. That access was offered,
considered, and declined. Nothing in this stack holds a broker credential.
