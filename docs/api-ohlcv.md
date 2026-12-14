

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
