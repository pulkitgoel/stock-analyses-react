# Intraday 5-minute API

Public, read-only. Serves `/var/www/stock-analyses` from
`/mnt/disk2/ohlcv/intraday.db`.

## What this is — and what it is not

**It is a prototype feed, not a money-grade one.** Bars come from Yahoo's chart
API, captured daily into our own store so the history outlives Yahoo's 60-day
window. That is a deliberate stopgap until a broker API is connected.

What is true of the source:

- 5-minute bars, **75-76 per session** — an Indian trading day is 75 bars
- Complete sessions in the current sample; 4,501 bars over 60 sessions for one stock
- **Unofficial**: Yahoo can gap, duplicate or revise a bar without notice
- **No delivery data**, no depth, no order book
- Upstream retention is 60 days, which is why we capture daily

What is not available free at all: NSE sells real-time and intraday feeds as
products, with terms that exclude redistribution and automated decisioning.
NSE's own chart endpoint returns an empty payload from this network, plain and
through the stealth browser.

## Endpoints

| Call | Returns |
|---|---|
| `GET /api/intraday/RELIANCE` | last 500 bars (about 6-7 sessions) |
| `GET /api/intraday/RELIANCE?date=2026-12-11` | one session, 75 bars |
| `GET /api/intraday/RELIANCE?interval=1m` | 1-minute, where captured |
| `?limit=2000` | cap bars returned |

Timestamps are **UTC ISO instants**; IST is UTC+05:30, so a 09:15 IST open is
`03:45:00+00:00`.

```json
{
  "symbol": "RELIANCE",
  "interval": "5m",
  "source": "Yahoo chart API capture (prototype, unofficial)",
  "sources": {"primary": "...", "why": "...", "not_used": {...}, "timezone": "..."},
  "session": "2026-12-11",
  "count": 500,
  "bars": [{"ts": "2026-12-11T05:00:00+00:00", "open": 1279.1, "high": 1281.0,
            "low": 1278.2, "close": 1280.4, "volume": 183420}]
}
```

## Coverage

- **128 symbols**: the Nifty 100 plus the site watchlist, rebuilt with
  `intraday-ingest.py --build-list`
- **2026-09-15 to 2026-12-11**, 546,115 bars, 97 MB
- INDO-MIM is missing: Yahoo has no series for it yet
- Captured weekdays at **15:50 IST** (cron `4d9528ab7083`, script-only),
  re-reading three days so a missed run self-heals

## The honest ranking of intraday sources

1. **Broker API (Kite Connect)** — the only money-grade option: exchange-sourced
   candles, adjustable intervals, no gap risk, and it comes with order state.
   Requires an authenticated session. This replaces Yahoo the day it is wired,
   with no schema change.
2. **Yahoo 5-minute capture (in use)** — fine for studying opening ranges,
   prototyping entry timing and building a research archive. Not for triggering
   real orders.
3. **Synthetic bars from quote polling** — possible, but it samples a price once
   a minute and misses intra-bar extremes. Worth it only for symbols a broker
   will not cover.
4. **NSE endpoints** — no intraday series exposed to an unauthenticated client.

## What this means in practice

Entry timing, opening-range work and intraday replay remain **paper exercises**
on this data. A backtest that needs intraday fills should state that its bars are
Yahoo-captured. Nothing here should price an order.
