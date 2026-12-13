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

**This endpoint needs the stealth fetcher.** A plain request to NSE's
event-calendar gets a redirect and a browser gets an HTTP/2 protocol error. It is
cached for ten minutes.

**Coverage is short-dated.** NSE publishes near-term meetings — roughly the next
two weeks — so a 60-day query returns only what the exchange has scheduled. A
company can also add a meeting at short notice, so re-check the day before.

## `GET /api/results/SYMBOL` — what

Quarterly numbers from Screener's public company page.

```
GET /api/results/RELIANCE
GET /api/results/RELIANCE?quarters=4
GET /api/results/TCS?standalone=1
```

Verified: Reliance Sep 2026 sales ₹3,30,601 Cr, net profit ₹29,550 Cr, EPS ₹18.88;
TCS Sep 2026 sales ₹73,188 Cr, net profit ₹13,934 Cr; Oriana Sep 2026 sales
₹1,000 Cr, net profit ₹135 Cr.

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
