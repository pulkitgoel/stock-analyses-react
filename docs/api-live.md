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

## Depth endpoint

`GET /api/depth/RELIANCE` — the book on its own, with the derived numbers a
trigger actually needs:

```json
{
  "symbol": "RELIANCE",
  "last": 1284.7,
  "best_bid": 1284.5, "best_ask": 1284.8,
  "spread": 0.3, "spread_pct": 0.023, "mid": 1284.65,
  "bid_qty": 1500, "ask_qty": 1200,
  "imbalance": 0.111,
  "depth_available": true,
  "bid": [{"price": 1284.5, "qty": 1000, "orders": 3}, "..."],
  "ask": [{"price": 1284.8, "qty": 800, "orders": 4}, "..."],
  "as_of": "...", "source": "Kite Connect via Azure Function"
}
```

- **spread / spread_pct / mid** — the cost of crossing, relative to the mid
- **imbalance** — (bid qty − ask qty) / total, positive when buyers are stacked
- **depth_available** — true only when at least one level carries quantity, so an
  after-hours zeroed book never reads as a live market

Verified on a synthetic five-level book: bid 1284.50 × 1000 and 1284.40 × 500
against ask 1284.80 × 800 and 1284.90 × 400 returns spread 0.30, mid 1284.65,
spread 0.023% of mid, imbalance +0.111. Empty and zeroed books return nulls and
`depth_available: false`. **Live-market verification is pending a trading
session** — Saturday, the book is empty by definition.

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
