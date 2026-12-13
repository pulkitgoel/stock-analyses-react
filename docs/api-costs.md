# Fees and slippage

Two different things, deliberately kept apart:

- **Charges** are a published schedule — exact, verifiable, and they change by
  circular rather than by day.
- **Slippage** is an assumption. There are no live fills yet, so it cannot be
  measured. Every backtest is optimistic by at least that amount.

`GET /api/costs` — the schedule. `GET /api/costs/calc` — what a trade actually
costs.

## Endpoints

```
GET /api/costs
GET /api/costs/calc?qty=100&price=1284.70&product=delivery
GET /api/costs/calc?qty=100&price=1284.70&product=intraday&exit_price=1300
GET /api/costs/calc?qty=100&price=1284.70&product=futures&slippage_bps=25
```

Products: `delivery`, `intraday`, `futures`, `options`. Zerodha is the broker,
and the schedule is stored in `data/broker_charges.json`.

## Worked example — 100 RELIANCE delivery, buy 1284.70, sell 1300

| Leg | STT | Exchange | Stamp | GST | DP | Total |
|---|---|---|---|---|---|---|
| Buy | 128.47 | 3.94 | 19.27 | 0.73 | 0 | **152.55** |
| Sell | 130.00 | 3.99 | 0 | 0.74 | 15.34 | **150.20** |

- Gross P&L ₹1,530.00
- Charges ₹302.75
- Slippage at 10 bps on ₹2,58,470 turnover: ₹258.47
- **Net ₹968.78**
- **Break-even move: 0.437%** — the stock must rise that much before the trade
  makes a rupee

That last number is the one that decides whether a strategy exists at all. A
0.5% target on a 0.44% cost base is not a strategy.

## Intraday is cheaper per leg, not free

100 RELIANCE intraday, ₹1,284.70 → ₹1,300: buy leg ₹32.26, **total charges
₹93.22**, net ₹1,178.31, **break-even 0.274%**. With the exit left at the entry
price the charges are ₹92.78 and the break-even 0.272% — lower because the sell
leg is smaller, not because the rate changed.

Brokerage is ₹20 capped, STT is sell-side only, and stamp duty is a tenth of the
delivery rate — but DP charges vanish and both legs still pay exchange fees.

**Exit price matters.** Pass `exit_price=` (or its alias `sell_price=`). An
unrecognised parameter returns 400 with the allowed list rather than silently
falling back to the entry price, which would understate the cost of any trade
that moves.

## Slippage is labelled as an assumption

```json
"slippage_basis": "assumption",
"slippage_bps": 10,
"slippage_cost": 258.47
```

Defaults: 5 bps large-cap liquid, 10 bps mid-cap, 25 bps small-cap illiquid. The
schedule suggests these; `?slippage_bps=` overrides.

**This is not measured.** Until there are execution records — real fills against
real quotes — slippage stays a conservative constant, and any backtest that
ignores it is optimistic by that amount. The toolkit's own backtest found no edge
after costs, which is the honest starting point.

## Monthly review

`~/.hermes/scripts/zerodha-charges-watch.py` fetches the charges page and
compares fourteen rate patterns against the last snapshot. It prints only when a
number moves; empty output sends nothing. Cron `6ad36cc93330` runs it on the
first of each month at 08:00 IST, no LLM.

When it does fire, update `data/broker_charges.json` and the `retrieved` date.

## Honest limits

- **No execution records exist.** Without orders there are no fills, so neither
  realised slippage nor realised charges can be measured — only modelled.
- **One broker.** These are Zerodha's published rates; another broker means a new
  product block in the JSON.
- **STT and stamp duty are statutory**; they change with the Finance Act, not
  with the broker, and the watcher tracks them only as they appear on the page.
- **GST is charged on brokerage + exchange + SEBI**, not on STT or stamp duty —
  the arithmetic in `_leg()` follows the published rule rather than applying 18%
  to everything.
