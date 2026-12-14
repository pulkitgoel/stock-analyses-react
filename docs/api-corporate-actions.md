# Corporate actions API

`GET /api/actions/RELIANCE` — splits, bonuses, dividends, demergers and the rest,
with the adjustment factor where the exchange publishes one.

```
GET /api/actions/RELIANCE
GET /api/actions/RELIANCE?from=2024-01-01&to=2026-12-31
GET /api/actions/ORIANA
```

## Sources, in order

1. **NSE MCP `get_corporate_actions`** — mainboard. Returns `exDate`,
   `actionType`, `purpose` and **`adjustmentFactor`**, which is the field a price
   series must be rebased on.
2. **NSE's raw corporate-actions feed via the stealth browser**, with
   `index=equities` first and `index=sme` second. This exists because the MCP
   returns **zero actions for NSE Emerge symbols that do have them** — Oriana
   came back empty from the MCP and correctly returned its face-value split from
   the SME feed.

Every response names which path answered in `source`, so there is no ambiguity
about the provenance of an adjustment.

## Response

```json
{
  "symbol": "RELIANCE",
  "from": "2015-01-01", "to": "2026-12-12",
  "count": 16,
  "source": "NSE MCP get_corporate_actions",
  "actions": [
    {"ex_date": "2026-06-05", "type": "DIVIDEND",
     "purpose": "Dividend - Rs 6 Per Share",
     "adjustment_factor": 1.0, "record_date": null, "face_value": null,
     "source": "NSE MCP get_corporate_actions"}
  ]
}
```

SME example, where the raw feed answers:

```json
{"ex_date": "18-Sep-2026", "record_date": "18-Sep-2026",
 "type": "SPLIT",
 "purpose": "FACE VALUE SPLIT (SUB-DIVISION) - FROM RS 10/- PER SHARE TO RS 2/- PER SHARE",
 "adjustment_factor": 0.2, "price_factor": 0.2, "volume_factor": 5.0,
 "parsed": true,
 "detail": {"ratio": "5:1", "old_face_value": 10.0, "new_face_value": 2.0},
 "derived": true, "face_value": "2",
 "source": "NSE raw corporate actions (sme index) via stealth fetch"}
```

## Normalised fields

Every action now carries the two numbers a price series needs, derived from the
purpose text when the exchange does not supply them:

| Field | Meaning |
|---|---|
| `type` | `SPLIT`, `BONUS`, `CONSOLIDATION`, `DIVIDEND`, `RIGHTS`, `BUYBACK`, `DEMERGER`, `AGM`, `OTHER` |
| `price_factor` | multiply historical prices on or before `ex_date` by this |
| `volume_factor` | multiply historical volumes by this (the inverse) |
| `recognised` | true when the event type was identified (54 of 54 for TCS) |
| `parsed` / `detail` | whether numeric detail was extracted (49 of 54 — buybacks carry no ratio) |
| `derived` | true when we computed the factor rather than reading it from NSE |

Worked examples, both verified:

- **Split 10 → 2** (Oriana): `price_factor 0.2`, `volume_factor 5.0`, ratio `5:1`
- **Bonus 1:1** (Reliance, 2017 and 2024): `price_factor 0.5`, `volume_factor 2.0`
- **Dividend**: `price_factor 1.0` — no price restatement, only a total-return adjustment

## Dates are ISO and the range is enforced

Every `ex_date` and `record_date` is normalised to `YYYY-MM-DD`, whichever format
the feed used, and rows outside `from`/`to` are dropped locally. Some upstream
responses return their full history regardless of the window; the endpoint does
not pass that through.

## record_date is filled from the raw feed

The MCP returns no record date at all. The raw NSE feed does — but only when the
request carries an explicit date range. Without `from_date`/`to_date` it returns
roughly the last twenty rows, which is why an early version filled just 20 of 54
TCS actions. With the range, **51 of 54 carry a real date**. The remaining three
— 5 June 2015, 6 June 2016, 13 June 2017 — have no record date at NSE either;
those rows are AGM-cum-dividend where the exchange never published one.

NSE writes a literal `-` for "no date". That placeholder is normalised to
`null`: a `-` in a date field is worse than an empty one, because it passes a
truthiness test and silently inflates a coverage count. Consumers should key off
`ex_date`, which is always present.

## Using it correctly

**Rebase the series before any indicator.** A 9:1 bonus or a 10→2 split looks
like an 80-90% crash in unadjusted prices — that misread made Oriana look like a
collapse when the stock had merely split. Apply `adjustment_factor` to prices on
and before `ex_date`.

Where the factor is `null` (SME feed), read the `purpose` text: "FACE VALUE SPLIT
FROM RS 10 TO RS 2" means divide historical prices by five.

## Coverage limits, stated plainly

- **Mainboard: complete**, with adjustment factors.
- **SME: covered by the fallback**, but only while the stealth fetch works and
  without an adjustment factor.
- **BSE-only companies: not covered.** This is an NSE feed; a company listed
  solely on BSE will return nothing.
- **No BSE/NSE cross-check.** For a dual-listed name the NSE record is taken as
  authoritative.

## Why not a browser MCP

The stealth fetcher already exists on this box and is what reaches NSE past its
Akamai wall. Adding a Chrome MCP would put a second browser stack in the path
without adding a data source — the gap here was the SME index parameter, not the
transport.
