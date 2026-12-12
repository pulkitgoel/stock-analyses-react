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
  "source": "NSE (exchange quote service, MCP; no login)",
  "age_seconds": 112151,
  "market_open": false,
  "is_stale": false,
  "depth_available": false,
  "depth_note": "Five-level depth requires a broker or licensed feed; no free source exists."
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

**Freshness is computed, not assumed.** During a live session (weekdays
09:15–15:30 IST) an `as_of` older than five minutes sets `is_stale: true`. A
consumer should refuse to trigger on a stale print.

## Depth

`depth_available` is always `false` and that is not a bug. Five-level bid/ask
needs a broker or a licensed exchange feed; NSE's `quote-equity` endpoint that
carries it is blocked from this network and the data itself is licensed. An
order cannot be priced off a book we cannot see, which is why execution remains
paper-only.

## Depth, now that Azure holds the broker key

A small Azure Function (`kite-data-auedd3deb5abe8d3.westus3-01.azurewebsites.net`)
holds the Zerodha credentials and exposes four data endpoints behind an
`X-Api-Key` header. This server knows only that key; the API secret and the daily
access token never leave Azure.

`/api/live` merges the two sources: **NSE's quote for price, volume and 52-week
range, plus Kite's five-level book for depth.** When the book is empty — outside
session hours, or before the token is renewed — `depth_available` is `false`,
and the quote falls back to NSE alone rather than failing.

`depth` carries five bid and five ask levels with price, quantity and order
count. That is the only part of this endpoint that needs the broker, and it is
why the Azure split exists: the credential lives where it can be audited and
revoked, and this machine never holds it.
