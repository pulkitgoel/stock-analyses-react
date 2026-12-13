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

## What is not covered: price bands

`price_band` is **null**, deliberately. NSE's circuit endpoint (`quote-equity`)
is blocked from this IP, plain and through the stealth browser, and bhavcopy
carries prices and delivery but no bands. A guessed band would be worse than no
band, because a wrong upper circuit looks like a valid target.

**Consequence:** an order cannot be priced against a circuit we cannot see. Paper
mode stays the honest default, and only the broker is authoritative at order
time.

## Freshness

ASM, GSM and ban lists change daily after the close. The endpoint refetches them
hourly and reports `as_of`; there is no separate cron because the cache is
time-based.

## Verification

- A2ZINFRA — BE series, `intraday_allowed: false`, ASM Stage I (short-term)
  since 11 Dec 2026, `order_ready: false`
- AMBUJACEM — EQ, in the F&O ban list for 14 Dec 2026, `order_ready: false`
- RELIANCE — EQ, no surveillance, not banned, `order_ready: true`
