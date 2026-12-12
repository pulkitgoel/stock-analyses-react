# Instrument master API

Public, unauthenticated, read-only. Served by `vault-notify` at
`/var/www/stock-analyses/notification_server.py` from
`/var/www/stock-analyses/data/instruments.json`.

The file is rebuilt every weekday at 08:05 IST by
`~/.hermes/scripts/instruments-fetch.py` (cron job `77783002481c`, script-only,
no model, no tokens). It joins two public sources:

- **NSE `EQUITY_L.csv`** — authoritative for which symbols trade, with company
  name, series, ISIN, listing date and face value.
- **Kite's public instruments dump** (`https://api.kite.trade/instruments`, no
  key required) — supplies `instrument_token`, `exchange_token`, `tick_size`
  and `lot_size`. These are the identifiers an order needs.

## Endpoints

| Call | Returns |
|---|---|
| `GET /api/instruments` | the whole master (about 880 KB, 2,648 records) |
| `GET /api/instruments/RELIANCE` | one record, 404 if unknown |
| `GET /api/instruments?symbol=A,B,C` | selected symbols |
| `GET /api/instruments?q=sky gold` | symbol or company-name search |
| `GET /api/instruments?series=EQ` | one series |
| `GET /api/instruments?tradable=1` | EQ series that also has an instrument token |
| `GET /api/instruments?limit=50` | cap the records returned |

Filters combine. The envelope is:

```json
{
  "generated_at": "2026-12-12T11:03:00+00:00",
  "sources": {"list": "...", "instrument_ids": "...", "note": "..."},
  "universe": {"nse_rows": 2648, "equity_series": 2428,
               "with_instrument_token": 2424, "without_token": 4},
  "count": 2424,
  "returned": 2,
  "instruments": [...]
}
```

Each record:

```json
{
  "symbol": "RELIANCE",
  "name": "Reliance Industries Limited",
  "exchange": "NSE",
  "series": "EQ",
  "isin": "INE002A01018",
  "listing_date": "29-NOV-1995",
  "face_value": "10",
  "tick_size": 0.1,
  "lot_size": 1,
  "instrument_token": 738561,
  "exchange_token": 2885,
  "instrument_type": "EQ",
  "tradable": true,
  "yahoo_symbol": "RELIANCE.NS"
}
```

## Field notes

- `tradable` means **series EQ and an instrument token exists** — not that the
  stock is currently permitted for your account or free of surveillance.
- `tick_size` and `lot_size` come from the broker master, so they match what an
  order must use, not a rounded exchange convention.
- Symbols present in `EQUITY_L.csv` but absent from the Kite dump are kept with
  null tokens and `tradable: false`. They can be researched but not ordered.
- BSE codes are not included; this master is NSE-only.

## Limits

This is a reference list, not a feed. It does not carry price bands, ASM/GSM
surveillance status, or live eligibility. Those need either exchange circulars
or the broker's risk API at order time.
