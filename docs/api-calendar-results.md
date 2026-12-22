# Results and event calendar

Two endpoints, because "when are the results" and "what were the results" come
from different places and only one of them is an exchange record.

## `GET /api/calendar` — when

Upcoming board meetings from NSE's event calendar, with results dates flagged.

```
GET /api/calendar
GET /api/calendar?days=60
GET /api/calendar?from=2026-12-01&to=2026-12-05
GET /api/calendar?symbol=RELIANCE
```

```json
{
  "from": "2026-12-13", "to": "2027-01-12",
  "count": 13, "results_count": 0,
  "source": "NSE event calendar via stealth fetch",
  "meetings": [
    {"date": "2026-12-14", "days_away": 1, "symbol": "SHAH",
     "company": "Shah Metacorp Limited",
     "purpose": "Stock Split/Other business matters",
     "detail": "To consider Consolidation of equity shares and other business matters",
     "kind": "corporate_action", "is_results": false}
  ]
}
```

`kind` is one of `results`, `dividend`, `fund_raising`, `corporate_action`,
`other`. `is_results` is the flag a swing trader actually needs, because a
results date is overnight gap risk.

Every response carries `as_of` (UTC fetch time) and every meeting carries its
`source_url` (the NSE calendar) and `filings_url` (that symbol's announcement
feed, where the board-meeting intimation sits).

`detail_quality` marks the description text: `ok`, `absent`, or `unreliable`.
NSE occasionally welds two sentences together — one meeting's description read
"Preferential BaTo consider Fund Raising". Those are returned as `detail: null`
with `unreliable`, because a welded string is worse than no string. `purpose`
is unaffected and remains the clean field.

**This endpoint needs the stealth fetcher.** A plain request to NSE's
event-calendar gets a redirect and a browser gets an HTTP/2 protocol error. It is
cached for ten minutes.

**Coverage is short-dated.** NSE publishes near-term meetings, so a default
30-day query can look empty in a quiet week and a 60-day query returns only what
the exchange has scheduled. In mid-December the 30-day window had zero results
meetings while the 60-day window already held three — India Cements on 16
January, UltraTech on 18 January, Coforge on 22 January, each confirmed against
its exchange filing. A company can also add a meeting at short notice, so
re-check the day before.

## `GET /api/results/SYMBOL` — what

Quarterly numbers from Screener's public company page.

```
GET /api/results/RELIANCE
GET /api/results/RELIANCE?quarters=4
GET /api/results/TCS?standalone=1
```

Verified: Reliance Sep 2026 sales ₹3,30,601 Cr, net profit ₹29,550 Cr, EPS ₹18.88;
TCS Sep 2026 sales ₹73,188 Cr, net profit ₹13,934 Cr; Oriana Sep 2026 sales
₹1,000 Cr, net profit ₹135 Cr. Also matched for HDFCBANK, INFY, ICICIBANK, SBIN,
LT and ITC.

**Units and accounting basis are explicit.** `units` states that sales, expenses,
operating profit and net profit are ₹ crore, OPM is a percentage and EPS is ₹ per
share. `basis_note` states the caveat that matters: Screener reports net profit
after tax but **before minority interest**. HDFC Bank's ₹21,537 Cr is that figure;
the consolidated result attributable to owners is ₹20,700 Cr. The exchange filing
is the authority on the headline number.

## Outcomes are explicit, so a failure is never mistaken for a finding

Every response carries `usable` and `failure_class`:

| `usable` | `failure_class` | Status | Meaning |
|---|---|---|---|
| true | null | 200 | quarters parsed |
| false | `throttled` | 429 | Screener rate-limited us — `retryable: true`, retry after 30 s |
| false | `upstream` | 502 | Screener error — `retryable: true` |
| false | `parse` | 502 | table present, layout not recognised — `retryable: false` |
| false | `not_found` | 404 | no such table or slug |

A pipeline should exclude a candidate only on an investment finding. `throttled`,
`upstream` and `parse` mean the data was not read — mark the candidate unverified
and retry, do not drop it. That distinction is why APLLTD and TATACOMM looked
rejected when they were only unread.

Requests are paced at 0.8 s and a 429 is retried three times with backoff before
the endpoint reports it.

## Why both

- The calendar is the exchange's own record: dated, with the meeting purpose.
- Screener gives the reported numbers after the fact, and is where concall
  transcripts live.
- Neither replaces the other. A date without numbers is a reminder; numbers
  without a date are history.

## Screener: what we use it for, and what we do not

Use Screener for quarterly numbers, annual statements, shareholding and concall
transcripts — it is the fastest structured source for all four, and the pages are
public.

Do not use it for the event calendar. It has no forward board-meeting feed, and
the exchange publishes changes first. Third-party calendars also go stale when a
meeting moves.

## The watcher

`results-watch.py` runs at 20:30 IST and stays silent unless a watchlist company
files something or has a board meeting. It reads the same NSE calendar and
announcement feeds, so what it reports and what these endpoints return cannot
disagree.

### Staleness

A results page can stop updating without error. `/api/results` therefore returns
`latest_period`, `latest_period_end`, `age_days`, `stale` and `stale_note`. When
the newest quarter is more than **180 days** old the response still carries the
numbers but `usable` becomes `false` with `failure_class: "stale"` and
`retryable: false` — text it as unusable financial context, not as a fetch
failure.

Live example: JUSTDIAL ended at Mar 2024 — `stale: true`, `age_days: 988` — while
the stock still traded daily; TCS at Sep 2026 reads `stale: false`, 75 days.

### `quarters`

`quarters` (default 8, max 13) caps how many trailing quarters are returned; the
full series is cached per symbol and basis, so a later request with a different
count is served from the same fetch. Before that fix the cache key ignored the
count, so the first caller's slice was returned to everyone for 30 minutes.
Ask for 5 or more when comparing the current quarter with the same quarter a
year earlier.

### Results caching and Screener pacing

Screener allows about two quick page hits before answering 429, so a cold burst of
results requests is slow by nature. The endpoint now:

- caches a symbol's full quarterly series for **6 hours** (it changes quarterly);
- deduplicates concurrent requests for the same symbol (single-flight);
- paces Screener at **3 s**, widening to 8 s on a 429, narrowing on success;
- pre-warms the list in `~/.hermes/state/results-prewarm.txt` every 15 minutes when the
  cached copy is older than four hours — the current holdings are in that list, so their
  reviews read from cache instead of waiting on Screener.
