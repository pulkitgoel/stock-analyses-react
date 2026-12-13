# Market calendar and status

Two endpoints and one yearly file. This is not a daily feed — it is a holiday
list plus correct clock logic, and the clock logic is where the money is.

## `GET /api/market/status` — is the exchange open right now

```json
{
  "as_of": "2026-12-13T09:10:55Z",
  "now_ist": "2026-12-13T14:40:55+0530",
  "date": "2026-12-13", "weekday": "Sunday",
  "is_open": false,
  "phase": "weekend",
  "reason": "Sunday",
  "session": {"pre_open": "09:00", "open": "09:15", "close": "15:30",
              "closing_auction_end": "15:40"},
  "holiday": null,
  "next_open_ist": "2026-12-14T09:15:00+0530",
  "calendar_generated_at": "2026-12-13T09:10:43Z"
}
```

Phases, in order: `pre_market` (before 09:00), `pre_open` (09:00–09:15),
`open` (09:15–15:30), `closing_auction` (15:30–15:40), `closed`, `weekend`,
`holiday`.

Verified against fixed clocks:

| Time (IST) | Phase |
|---|---|
| Mon 09:05 | `pre_open` |
| Mon 10:00 | `open`, `is_open: true` |
| Mon 15:35 | `closing_auction` |
| Mon 16:00 | `closed` |
| 26 Jan 10:00 | `holiday`, reason Republic Day |

The closing auction applies to F&O stocks; cash-market trading stops at 15:30.
`segment=FO` returns the F&O holiday list.

## `GET /api/market/holidays?year=2026&segment=CM`

Twenty trading holidays for 2026, each with date, weekday and description —
including 15 January for the Maharashtra municipal elections, which a generic
calendar would miss.

`calendar_generated_at` tells you when the list was fetched. A list refreshed a
year ago is still correct unless a circular changed it.

## Refresh

`~/.hermes/scripts/market-calendar-fetch.py` pulls NSE's holiday master through
the stealth fetcher and writes `/var/www/stock-analyses/data/market_calendar.json`.
Cron job `50578b4ac5e7` runs it every 1 January at 07:30 IST, no LLM involved.

NSE publishes the next year's list near the end of the previous year, so a
January refresh picks it up. Special sessions — Muhurat trading, one-off changes
— are announced by circular, not in this feed; add them to `special_sessions` in
the JSON, which the status endpoint already honours.

## Why this matters more than it looks

An entry taken at 15:29 on an MIS position is a forced square-off, not a trade.
The endpoint exists so that "is the market open" is a fact a job can check,
rather than something a person remembers.
