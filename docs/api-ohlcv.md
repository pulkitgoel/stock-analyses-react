

## Series and the canonical bar

The table stores every bhavcopy line under `(symbol, series, date)` — EQ, BE,
BZ, RR, SM, ST and the small `T0` (T+0 settlement) lines — so provenance is
never lost. The API returns **one canonical bar per session**: EQ first, then
BE, BZ, RR, SM, ST, anything else. Pass `?series=BE` (or `T0`, `SM`, ...) to get
that series alone.

Why this matters: bhavcopy writes a `T0` line for a handful of shares next to
the real EQ line. The table used to be keyed `(symbol, date)`, so a T0 stub
(3 shares) overwrote the day's actual bar on 241 symbol-days. That is fixed at
both ends: the key includes the series, and the API picks the canonical one.

Bars change series over a symbol's life (BE during trade-to-trade, SM before an
SME migration). History is continuous across those changes; a client that
filters to EQ only will see gaps where a BE or SM stretch sat. Keep `series`
on each bar and decide what to trust from it rather than discarding rows.

## Missing-bar reasons (batch `GET /api/ohlcv?symbols=...&from=&to=`)

Every session in the range that has no bar for a symbol is listed with the
reason it has no bar, so a scanner never has to guess between "the stock did
not trade" and "the feed is missing".

```json
{
  "sessions": {
    "from": "2025-12-16", "to": "2026-12-22",
    "ingested_sessions": 252, "expected_sessions": 253,
    "first_ingested": "2025-12-16", "last_ingested": "2026-12-22",
    "ingest_status": "complete | pending | unknown",
    "pending_sessions": ["2026-12-23"],
    "last_session": {"date": "2026-12-22", "rows": 3595, "file_bytes": 406402,
                     "ingested_at": "2026-12-22T18:47:03Z", "origin": "ingest",
                     "status": "complete", "source": "NSE bhavcopy (sec_bhavdata_full)"},
    "source": "NSE bhavcopy (sec_bhavdata_full)",
    "as_of": "2026-12-23T08:23:16Z"
  },
  "missing": {
    "ICICILIFE": {
      "listed_on": "2016-09-29", "previous_symbol": "ICICIPRULI",
      "bar_count": 42, "first_bar": "2026-10-23", "last_bar": "2026-12-22",
      "counts": {"not_listed": 0, "renamed": 210, "suspended": 0,
                 "confirmed_no_trade": 0, "unknown": 0},
      "reasons": {"not_listed": [], "renamed": ["2025-12-16", "..."], "...": []},
      "suspension_windows": [],
      "status": "current | no_bar_on_last_session | no_bars_in_range"
    }
  }
}
```

Reasons, each evidenced from stored data:

- `not_listed` — the session is before the security's NSE listing date
  (`data/instruments.json`).
- `renamed` — the company traded that day under its previous symbol
  (`data/symbol_identities.json`). Identity history is a separate dataset from
  corporate-action price adjustments.
- `suspended` — no exchange bar for 20+ consecutive sessions, and trading
  resumed later. Inferred from bhavcopy absence (no exchange suspension notice
  is stored), so treat it as "long halt", not a legal status.
- `confirmed_no_trade` — listed, not suspended, and NSE published no row for
  the symbol that day. Illiquid scrips trade a few times a month; these dates
  are real no-trade sessions, not gaps.
- `unknown` — the session is not ingested yet (`pending_sessions`), or the
  symbol is not in the instrument master. Never guess over these.

Ingest audit: the `sessions` table in `ohlcv.db` holds one row per ingested
bhavcopy file (`date, source, rows, file_bytes, ingested_at, origin, status`).
`origin` is `ingest` when the ingester wrote it (with a UTC `ingested_at`) and
`backfill` for sessions recorded before timestamps were tracked (`ingested_at`
is then null). `file_bytes` is 406402 for 2026-12-22 — comparable to the
exchange file size, so a truncated download is visible.

`/api/ohlcv/<SYMBOL>` (single) carries the same `sessions` block and its own
`missing` object alongside the older `no_trade_dates` list.

## Symbol identity history

`GET /api/instruments/history` lists every recorded rename; 
`GET /api/instruments/history/ICICILIFE` returns that symbol's chain:

```json
{"symbol": "ICICILIFE", "previous_symbol": "ICICIPRULI",
 "identities": [{"symbol": "ICICILIFE", "previous_symbol": "ICICIPRULI",
   "effective_date": "2026-10-23",
   "evidence": {"previous_session": "2026-10-22",
                "new_symbol_prev_close": 431.0, "old_symbol_close": 431.0}}],
 "dataset": {"as_of": "2026-12-23", "source": "NSE bhavcopy: new symbol first bar vs previous symbol last bar, prev_close continuity"},
 "corporate_actions": "/api/actions/ICICILIFE"}
```

Evidence rule: the new symbol's first bar has a `prev_close` equal to the old
symbol's last close, and the old symbol stops appearing in the bhavcopy from
that date. A 404 means no rename is recorded for that symbol — not that the
symbol is confirmed unchanged.
