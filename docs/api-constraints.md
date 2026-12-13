# Trading constraints

`GET /api/constraints/RELIANCE` — everything that can get an order rejected.

This is the weakest free row in the data stack, and the endpoint is honest about
which parts of it are real.

## Endpoint

```
GET /api/constraints/RELIANCE
GET /api/constraints/A2ZINFRA
GET /api/constraints?type=asm       168 scrips
GET /api/constraints?type=gsm        68 scrips
GET /api/constraints?type=ban         6 scrips
```

```json
{
  "symbol": "AMBUJACEM",
  "instrument": {"series": "EQ", "tradable": true, "tick_size": 0.05,
                 "lot_size": 1, "delivery_only": false, "intraday_allowed": true},
  "asm": null,
  "gsm": null,
  "fno_ban": {"banned": true, "list_date": "14-DEC-2026"},
  "blockers": ["in the F&O ban list for 14-DEC-2026"],
  "price_band": null,
  "order_ready": false
}
```

## What is covered

- **Series and eligibility** from the local instrument master: EQ, BE, BZ.
  BE is Trade-to-Trade — 100% delivery, no intraday square-off — which is a
  restriction, not an untradable instrument. BZ is delivery-only.
- **ASM** — long-term and short-term frameworks, stage and effective date, from
  NSE's surveillance feed. 168 scrips on the current list.
- **GSM** — stage, surveillance code and description. 68 scrips.
- **F&O ban** — the ban file for the next trade date. 6 scrips.

`order_ready` is false when any hard blocker applies. `blockers` says why.

## Price bands come from the broker, when the broker is reachable

NSE cannot supply them: the circuit endpoint (`quote-equity`) is blocked from this
IP, plain and through the stealth browser, and bhavcopy carries prices and
delivery but no bands. A guessed band would be worse than none, because a wrong
upper circuit looks like a valid target.

Kite's quote payload carries `upper_circuit_limit` and `lower_circuit_limit`, so
the endpoint asks the Azure function for them:

```json
"price_band": {"upper": 1413.1, "lower": 1156.3, "last": 1284.7,
               "as_of": "2026-12-11 17:24:41",
               "as_of_note": "last trade time reported by the broker",
               "source": "Kite Connect quote"},
"price_band_source": "kite"
```

Verified live on 13 December 2026: RELIANCE 1156.30–1413.10 (10% either side of
1284.70), TCS 2382.00–2911.20, AMBUJACEM 329.55–402.75. `as_of` is the broker's
last-trade time, so outside a session it is the previous close's timestamp, not
the fetch time.

Three states, and the response never blurs them:

| State | Meaning |
|---|---|
| `price_band` populated | broker answered; bands are current as of `as_of` |
| `price_band: null`, `price_band_note` names the error | broker unreachable or token expired |
| `price_band: null`, note says no broker quote exists | symbol suspended or absent from the broker's NSE list (A2ZINFRA, BE series, is one) |
| `price_band: null`, note names the NSE block | no broker configured at all |

The Kite access token expires around 06:00 IST every day, so a morning call can
legitimately return no band until the token is refreshed. That is reported, not
hidden.

**Deployment note:** circuits require the current `function_app.py` — the quote
response gained `upper_circuit` and `lower_circuit` fields. Redeploy with the zip
command in `azure-kite-function/README.md` before expecting bands.

## Freshness

ASM, GSM and ban lists change daily after the close. The endpoint refetches them
hourly and reports `as_of`; there is no separate cron because the cache is
time-based.

## Verification

- A2ZINFRA — BE series, `intraday_allowed: false`, ASM Stage I (short-term)
  since 11 Dec 2026, `order_ready: false`
- AMBUJACEM — EQ, in the F&O ban list for 14 Dec 2026, `order_ready: false`
- RELIANCE — EQ, no surveillance, not banned, `order_ready: true`
