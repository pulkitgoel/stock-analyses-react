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
`open` (09:15–15:30), `closing_auction` (15:30–15:40), `matching` (15:40–15:45),
`transition` (15:45–15:50), `post_close` (15:50–16:00), then `closed`. Weekends
and holidays override all of it.

**`is_open` means continuous regular order entry, not "the exchange is quiet".**
The closing auction applies only to cash-market stocks that have derivative
contracts, and matching, transition and the post-close session are real exchange
activity without regular entry. The `contract_note` field states this in every
response.

Verified through the public API with `?at=`:

| Time (IST) | Phase | Activity |
|---|---|---|
| Mon 09:05 | `pre_open` | pre-open call auction |
| Mon 10:00 | `open`, `is_open: true` | continuous trading |
| Mon 15:35 | `closing_auction` | closing auction |
| Mon 15:42 | `matching` | closing auction matching |
| Mon 15:47 | `transition` | post-auction transition |
| Mon 15:55 | `post_close` | post-close session |
| Mon 16:05 | `closed` | no exchange activity |
| 26 Jan 10:00 | `holiday` | no exchange activity |

`segment=FO` returns the F&O holiday list.

## Replaying a fixed clock

```
GET /api/market/status?at=2026-12-14T10:00%2B05:30
```

Use `%2B` for the offset. A literal `+` in a query string decodes to a space, so
it reaches the server as `10:00 05:30`; the server now repairs that rather than
rejecting it, but the encoded form is the one to paste. A bare timestamp
(`at=2026-12-14T10:00`) is read as IST, and a `Z` timestamp is converted from UTC.

`at` accepts ISO 8601. The response
sets `simulated: true` so a replayed result can never be mistaken for the live
state. This exists so the phase ladder is testable from outside the server
instead of only by reading the code.

## `GET /api/market/holidays?year=2026&segment=CM`

Twenty trading holidays for 2026, each with date, weekday and description —
including 15 January for the Maharashtra municipal elections, which a generic
calendar would miss.

`calendar_generated_at` tells you when the list was fetched. A list refreshed a
year ago is still correct unless a circular changed it.

## Special sessions

`special_sessions` in the calendar marks days that are not normal weekdays —
Budget Saturdays (1 Feb 2025, 1 Feb 2026, 09:15–15:30) and Muhurat trading
(8 Nov 2026, 18:15–19:15). The status endpoint treats them as trading days and
uses their own hours:

```
?at=2026-02-01T10:00  -> open,  special "Union Budget session (Saturday)"
?at=2026-11-08T18:30  -> open,  special "Muhurat trading"
?at=2026-11-08T12:00  -> pre_market (before the 18:15 open)
```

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
