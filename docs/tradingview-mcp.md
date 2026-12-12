# TradingView MCP server

`~/.hermes/mcp/tradingview_mcp.py` — a stdio MCP server that exposes TradingView's
public scanner as three tools. Registered in `~/.hermes/config.yaml` under
`mcp_servers.tradingview`; tools appear as `mcp_tradingview_tv_*` after a gateway
restart.

## Why this instead of browser automation

TradingView's scanner endpoint answers a JSON POST with quotes, RSI, volume and
market cap for the whole NSE universe — 3,614 symbols in one call. Driving the
chart page through Chrome would take seconds per symbol, break on layout
changes, and need a login. The scanner needs neither.

Where a browser is still right: pages behind the login (custom indicators,
saved layouts, alerts). Those stay on the existing browser automation.

## Tools

| Tool | Arguments | Returns |
|---|---|---|
| `tv_quote` | `tickers="RELIANCE,MEESHO"` (max 50) | close, change %, volume, RSI, market cap, sector per symbol, plus a `missing` list |
| `tv_movers` | `direction=gainers\|losers`, `limit`, `min_turnover_cr` | today's biggest movers with a turnover floor |
| `tv_scan` | `min_price`, `min_volume`, `rsi_min`, `rsi_max`, `min_turnover_cr`, `limit`, `sort_by` | filtered NSE rows, sorted |

## Honest limits

- **Delayed outside a paid TradingView plan.** This is near-real-time, not tick.
- **No depth, no delivery percentage, no order book.** For those, the bhavcopy
  gives delivery after the close and a broker gives depth live.
- **Terms.** The scanner is a public endpoint TradingView uses for its own
  screener; using it programmatically sits outside a signed data agreement. Fine
  for research, not something to redistribute or to base execution on.

## Verification

Speaks JSON-RPC over stdio. Tested directly:

```
initialize  -> {"name": "tradingview", "version": "1.0.0"}
tools/list  -> tv_quote, tv_movers, tv_scan
tv_quote    -> RELIANCE 1284.7 +0.46% RSI 39.4 | MEESHO 265.6 +0.32% RSI 60.2
               SWIGGY 217.23 +12.67% RSI 66.1 | missing: NOSUCHSTOCK
tv_movers   -> BANCOINDIA +14.7%, HPL +14.1%, FAZE3Q +12.9%
```

## Activation

```bash
hermes gateway restart
```

Then the tools are available in every session as `mcp_tradingview_tv_quote`,
`mcp_tradingview_tv_movers`, `mcp_tradingview_tv_scan`.
