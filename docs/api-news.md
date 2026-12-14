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
GET /api/news/RELIANCE?resolve=1               also resolve publisher article URLs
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

Every response carries a top-level `as_of` (UTC fetch time) so a consumer can
judge freshness without reading an item.

## Timestamps are UTC

NSE filings arrive in IST with no timezone; RSS arrives in GMT. Mixing them as
strings puts a 13:05 IST headline below a 12:09 IST filing. Every item is
converted to UTC before sorting, carries `source_timezone` (`Asia/Kolkata` for
filings, `UTC` for headlines), and keeps `published_at_ist` for reading.

Verified on Reliance on 11 December: the 07:35Z headline (13:05 IST) now sorts
above the 06:39Z filing (12:09 IST), which is the true order.

## Publisher URLs

A Google News link is a JavaScript redirect — it cannot be followed with a plain
request, and the article page contains no publisher URL. With `?resolve=1` the
endpoint searches the exact headline and returns `canonical_url` only when the
result's domain matches the publisher named in the feed. Unmatched items return
null rather than a random outlet. Costs about five seconds per call; default is
off. `publisher_site` (the publisher's domain) is always present.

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

## Legal entities and related companies

`data/entity_aliases.json` ties each instrument to its legal name, its aliases and
the related companies that must not be confused with it. Tata Motors Limited and
Tata Motors Passenger Vehicles Limited share the words "Tata Motors", so a
related company is identified only by the words this one does not use —
"passenger", "vehicles". Those stories come back in `related_items` with a
`related_to` symbol instead of being merged or dropped.

## Deduplication

Headlines dedupe on a normalised title and on the URL with parameters stripped.

**`limit` caps headlines, never filings.** A combined cap truncated the primary
record whenever a company was busy: Tata Steel returned 13 of 26 filings because
13 filings plus 12 headlines hit the default limit of 25. Every filing is now
returned in full, and `count`, `filing_count` and `headline_count` report what
actually came back.

**Filings dedupe on their document, not their title.** Companies reuse subject
lines — several Tata Steel disclosures read "has informed the Exchange about
General Updates" — so title-based dedupe silently dropped half the primary
record. Verified against NSE's range-bounded feed after the fix: Tata Steel
26 of 26, Oriana 15 of 15, Reliance 8 of 8, with no missing and no extra rows.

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
