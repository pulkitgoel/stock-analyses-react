# Announcements API

`GET /api/announcements/ORIANA` — what the company told the exchange, newest first.

This is **not** the corporate-actions feed. An announcement is disclosure text; a
corporate action is the price adjustment. Oriana's 1:5 split appears in both, but
only the actions endpoint carries the adjustment factor, and only this one
carries the postal-ballot notice, the PPA update or the earnings transcript.

## Endpoint

```
GET /api/announcements/ORIANA
GET /api/announcements/ORIANA?limit=10
GET /api/announcements/ORIANA?days=30
```

```json
{
  "symbol": "ORIANA",
  "total": 328,
  "count": 5,
  "source": "NSE corporate announcements (sme index) via stealth fetch",
  "announcements": [
    {"date": "2026-12-08", "time": "12:27",
     "subject": "Oriana Power Limited has informed the Exchange about Copy of Newspaper Publication",
     "category": "Company Update",
     "pdf": "https://nsearchives.nseindia.com/corporate/ORIANA_08122026122654_...pdf",
     "size": "1.2 MB"}
  ]
}
```

## Notes

- Dates are normalised to `YYYY-MM-DD` with a separate `time`; the raw NSE string
  (`08-Dec-2026 12:27:25`) sorts incorrectly as text, which is why it is parsed.
- Coverage: mainboard via `index=equities`, SME via `index=sme`, through the
  stealth fetcher — the same split that hid Oriana's actions from the MCP.
- `total` is every announcement NSE holds for that symbol; `count` is what the
  limit returned.
- Every item carries its own `pdf` link. Verify it opens before publishing it.
