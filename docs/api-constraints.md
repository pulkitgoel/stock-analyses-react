# Trading constraints

`GET /api/constraints/RELIANCE` — everything that can affect an order on one
scrip: eligibility, circuit band, ASM, GSM, ESM and the F&O ban, with readiness
reported per product.

This is the weakest free row in the data stack, and the endpoint is explicit
about which parts are exchange fact, which are broker fact, and which are ours.

## Endpoints

```
GET /api/constraints/RELIANCE
GET /api/constraints/AMBUJACEM?product=fno
GET /api/constraints?type=asm       168 scrips
GET /api/constraints?type=gsm        68 scrips
GET /api/constraints?type=esm       222 scrips
GET /api/constraints?type=ban         5 scrips
```

## Two separate facts: exchange eligibility and broker routability

Conflating them is how a scrip looks tradable when it is not.

- `exchange_eligible` — the exchange permits trading: series EQ, BE or BZ and a
  record in the instrument master.
- `broker_orderable` — our broker can actually route an order: present in its
  instrument dump with a tick size and lot size.

They fail independently. 21STCENMGM is ESM Stage I and exchange-eligible, but the
broker has no routable record, so `broker_orderable: false` and the order is
blocked with that reason spelled out. A2ZINFRA is the same shape: BE series, no
broker quote.

## Three listing states, not two

A missing master record is not proof that a company is unlisted.

| `status` | `exchange_eligible` | Meaning |
|---|---|---|
| `ok` | true or false | in the instrument master; eligibility is known |
| `unmapped` | `null` | absent from our master, but an NSE feed (ASM, ESM, GSM, ban) names it — it is listed, we just cannot route it |
| `unknown_symbol` | `null` | no record anywhere |

RFBL is the worked example: not in our master, but NSE's ESM list carries it, so
`status: "unmapped"`, `listing_evidence: ["ESM"]`, `exchange_eligible: null`.
The order is still blocked — `broker_orderable: false` — but the response no
longer claims the exchange does not list it.

## Readiness is per product

The F&O ban restricts **derivatives**, not cash equity. A ban blocks new
derivative positions while allowing offsetting trades; buying the stock in the
cash market is unaffected. So readiness is computed twice:

```
GET /api/constraints/AMBUJACEM?product=cash   -> order_ready true
GET /api/constraints/AMBUJACEM?product=fno    -> order_ready false
```

`readiness.cash` and `readiness.fno` are both always returned, each with its own
`blockers` and `warnings`. `product` selects which one drives the top-level
`order_ready`.

## Flags carry a scope and a severity

Every finding is a flag with `code`, `scope` (`cash`, `fno` or `both`),
`severity` (`block`, `restrict`, `caution`) and a plain-English `detail`.

| Flag | Scope | Severity | Meaning |
|---|---|---|---|
| `UNMAPPED_INSTRUMENT` | both | block | absent from our master but named by an NSE surveillance feed; eligibility unknown, broker cannot route |
| `UNKNOWN_INSTRUMENT` | both | block | no record anywhere; nothing confirmed, treated as not orderable |
| `BROKER_NOT_ROUTABLE` | both | block | exchange may allow it; our broker has no routable record |
| `FNO_BAN` | fno | block | no new derivative positions; offsetting allowed; cash unaffected |
| `TRADE_TO_TRADE` | cash | caution | BE series: 100% delivery, no intraday square-off |
| `BZ_SERIES` | cash | caution | delivery only |
| `ASM_*` | both | caution | higher margins and tighter bands — not a prohibition |
| `ESM_*` | both | restrict | margin and settlement conditions; Stage II adds a 2% band and periodic call auction |
| `GSM_*` | both | restrict | graded surveillance: stage, code and the exchange's own description |

`order_ready` is a **pre-trade policy screen**, not an exchange ruling. A scrip
can be orderable while carrying margin or band warnings; read `warnings` as well
as `blockers`. The `order_ready_note` field says this in the response.

## Surveillance coverage

- **ASM** — 168 scrips: 124 long-term, 44 short-term; 150 at Stage I, 5 at
  Stage II, 2 at Stage III, 11 at Stage IV.
- **GSM** — 68 scrips. The feed's `gsmStage` is a **serial code** (LXII, LXIV),
  not the framework stage. Both the single-symbol response and the bulk
  `?type=gsm` list now expose the parsed stage in `stage` (I–IV, or 0) and keep
  the serial in `stage_code`.
- **ESM** — 222 scrips, with stage and the exchange's description.
- **F&O ban** — 5 scrips for 14 December 2026: AMBUJACEM, APLAPOLLO, KAYNES,
  MANAPPURAM, SAIL.

## Price bands

From the Kite quote, because NSE cannot supply them: the circuit endpoint is
blocked from this IP and bhavcopy carries no bands.

```
RELIANCE   1156.30 – 1413.10   last 1284.70
TCS        2382.00 – 2911.20   last 2646.60
AMBUJACEM   329.55 –  402.75   last  366.15
```

Three states:

- band populated, `as_of` = the broker's **last-trade time** — outside a session
  that is the previous close, not the fetch time
- band null, note says no broker quote exists (suspended, or absent from the
  broker's NSE list — A2ZINFRA)
- band null, note names the block or the token failure

The root `as_of` is the **fetch time**; `price_band.as_of` is the **trade time**.
Keep them apart in any decision log.

## Honest limits

- **No order-time authority.** A band can change intraday, and only the broker's
  risk system knows margin and eligibility at the instant of the order.
- **Kite token expires ~06:00 IST daily** — before refresh, bands are null with
  the reason stated; surveillance and eligibility still work.
- **ASM/GSM/ESM are policy screens, not prohibitions.** Treating them as hard
  blocks is a deliberate conservative choice, and the response says which
  severity it used.
- **F&O ban is the exchange list for the next trade date**, not live intraday
  ban state.
- **Instrument master is a nightly snapshot**; a symbol listed today may be
  absent until the next refresh.
