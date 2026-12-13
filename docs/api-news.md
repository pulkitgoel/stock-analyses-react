# News API — filings, headlines, and the identity gate

`GET /api/news/RELIANCE` — everything published about a company, newest first,
with the source and a timestamp on every item.

The order is deliberate: **exchange filings first**, headlines second. A filing
is a dated primary record; a headline is discovery, and discovery is where the
wrong company sneaks in.

## Endpoint

```
GET /api/news/RELIANCE
GET /api/news/RELIANCE?limit=10&days=7
GET /api/news/TATAMOTORS?name=Tata%20Motors    override an unresolved name
```

```json
{
  "symbol": "RELIANCE",
  "company": "Reliance Industries Limited",
  "name_resolved": true,
  "count": 8,
  "sources_used": ["NSE announcements", "Google News RSS"],
  "identity_filtered_out": 7,
  "window_days": 30,
  "items": [
    {"published_at": "2026-12-11T12:09", "source": "NSE filing", "kind": "filing",
     "title": "Reliance Industries Limited has informed the Exchange regarding a press release",
     "url": "https://nsearchives.nseindia.com/corporate/..."},
    {"published_at": "2026-12-11T07:35", "source": "Kotak Neo", "kind": "news",
     "title": "Reliance Industries Share Price Gains as RIL Agrees to Pay ...",
     "url": "https://news.google.com/rss/articles/..."}
  ]
}
```

## The identity gate

The failure mode in news is identity, not coverage. An earlier feed matched
unrelated companies on ticker-like names, so every headline must name the company
before it is returned:

1. The company name comes from the local instrument master (2,648 symbols), then
   from NSE's own corporate-action record, then falls back to the symbol.
2. Significant words are extracted, dropping legal suffixes and generic words
   (`limited`, `india`, `industries`).
3. A headline passes if it contains the symbol, or all the distinctive words, or
   most of them for long names.

`identity_filtered_out` reports how many were rejected. On Reliance that is
typically 5 to 7 per call — those are the lookalikes.

## Deduplication

Items are deduplicated on a normalised title key and on the URL with parameters
stripped. The same story arriving from a filing, an aggregator and an RSS feed
appears once.

## Known limits

- **Yahoo's per-symbol RSS is dead** — `feeds.finance.yahoo.com/rss/2.0/headline`
  returns an empty document. Google News RSS is the working free discovery path.
- **Headlines inherit the publisher's bias and errors.** A headline is a pointer
  to a story, never a fact to quote. Open the link.
- **Post-demerger symbols can have no resolvable name** (TATAMOTORS in this
  dataset). The endpoint returns zero with a `hint` rather than returning the
  wrong company's news; pass `?name=` to fix it.
- Filings come from NSE only; BSE-only companies are not covered.

## How this fits the rest of the research stack

| Need | Tool |
|---|---|
| What the company told the exchange | `/api/news`, `/api/announcements` |
| What the price did, with delivery | `/api/ohlcv` (bhavcopy) |
| Live price, index level | `/api/live`, `/api/indices` |
| Price adjustment for splits and bonuses | `/api/actions` |
| Fundamentals, concalls, shareholding | Screener (session skill) |
| Institutional buying | Deal files, FII/DII tracker |
| Wider context, broker notes, older articles | Tavily search and extract |
| Chart structure | TradingView scanner, ChartLens |
