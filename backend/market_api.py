"""Market data from our own endpoints instead of Yahoo.

The site exposes exchange-sourced data: bhavcopy OHLCV with delivery, five-minute
bars, NSE quotes, index history, surveillance constraints and the Zerodha cost
model. The toolkit's Yahoo path stays as a fallback for symbols or days the API
does not hold.

Every function returns plain Python; nothing here imports a third-party package.

    MARKET_API_BASE   override the host (default https://stocksfundamentals.online)
"""

import datetime as dt
import json
import os
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("MARKET_API_BASE", "https://stocksfundamentals.online").rstrip("/")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
UA = "Mozilla/5.0 (compatible; nse-trading-toolkit)"


class ApiError(Exception):
    pass


def _get(path, timeout=30):
    url = BASE + path
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore")[:200]
        raise ApiError("%s -> HTTP %s %s" % (path, exc.code, body))
    except (urllib.error.URLError, ValueError) as exc:
        raise ApiError("%s -> %s" % (path, exc))


def health():
    """Cheap probe: is the API answering at all?"""
    try:
        doc = _get("/api/market/status", timeout=12)
        return bool(doc.get("phase"))
    except ApiError:
        return False


def bars(symbol, days=400):
    """Daily bars oldest first: [{'d': date, 'o','h','l','c','v','delivery_pct'}]."""
    # The endpoint takes a row count, not a date range: ?limit is what works.
    doc = _get("/api/ohlcv/%s?limit=%d" % (urllib.parse.quote(symbol.upper()), int(days)))
    rows = doc.get("bars") or doc.get("data") or []
    out = []
    for b in rows:
        close = b.get("close")
        if close is None:
            continue
        out.append({
            "d": b.get("date"),
            "o": b.get("open"), "h": b.get("high"), "l": b.get("low"),
            "c": close, "v": b.get("volume") or 0,
            "delivery_pct": b.get("delivery_pct"),
        })
    return out[-int(days):]


def series(symbol, days=200):
    """Yahoo-shaped series for trader-scanner: t/c/o/h/l/v plus meta."""
    rows = bars(symbol, days)
    if not rows:
        raise ApiError("no bars for %s" % symbol)
    ts, out = [], {"o": [], "h": [], "l": [], "c": [], "v": []}
    for b in rows:
        stamp = dt.datetime.strptime(b["d"][:10], "%Y-%m-%d").replace(
            hour=15, minute=30, tzinfo=IST)
        ts.append(int(stamp.timestamp()))
        out["o"].append(b["o"]); out["h"].append(b["h"])
        out["l"].append(b["l"]); out["c"].append(b["c"]); out["v"].append(b["v"])
    last = rows[-1]
    out["t"] = ts
    out["meta"] = {
        "symbol": symbol.upper(),
        "regularMarketPrice": last["c"],
        "regularMarketVolume": last["v"],
        "dataSource": "bhavcopy",
        "lastDate": last["d"],
    }
    return out


def many(symbols, days=200, batch=25):
    """{symbol: series}, {symbol: error} using the multi-symbol endpoint."""
    data, failed = {}, {}
    symbols = [s.upper() for s in symbols]
    for i in range(0, len(symbols), batch):
        chunk = symbols[i:i + batch]
        try:
            doc = _get("/api/ohlcv?symbols=%s&days=%d" % (
                urllib.parse.quote(",".join(chunk)), int(days)))
        except ApiError as exc:
            for s in chunk:
                failed[s] = str(exc)
            continue
        got = doc.get("data") or doc.get("series") or doc.get("symbols") or {}
        for s in chunk:
            payload = got.get(s)
            if not payload:
                failed[s] = "no bars in the API"
                continue
            rows = payload if isinstance(payload, list) else (payload.get("bars") or [])
            rows = rows[-int(days):]
            series_doc = {"t": [], "o": [], "h": [], "l": [], "c": [], "v": []}
            for b in rows:
                try:
                    stamp = dt.datetime.strptime(str(b["date"])[:10], "%Y-%m-%d").replace(
                        hour=15, minute=30, tzinfo=IST)
                except (KeyError, ValueError):
                    continue
                series_doc["t"].append(int(stamp.timestamp()))
                for src, dst in (("open", "o"), ("high", "h"), ("low", "l"),
                                 ("close", "c"), ("volume", "v")):
                    series_doc[dst].append(b.get(src))
            if not series_doc["c"]:
                failed[s] = "no usable bars"
                continue
            series_doc["meta"] = {"symbol": s,
                                  "regularMarketPrice": series_doc["c"][-1],
                                  "regularMarketVolume": series_doc["v"][-1],
                                  "dataSource": "bhavcopy"}
            data[s] = series_doc
    return data, failed


def intraday(symbol, date=None, interval="5m"):
    """Five-minute bars for one session (default: the latest stored session)."""
    path = "/api/intraday/%s" % urllib.parse.quote(symbol.upper())
    qs = []
    if date:
        qs.append("date=%s" % date)
    if interval:
        qs.append("interval=%s" % interval)
    if qs:
        path += "?" + "&".join(qs)
    doc = _get(path)
    return doc.get("bars") or doc.get("data") or []


def intraday_many(symbols, date=None, interval="5m", batch=25):
    """Bars for many symbols in a few requests instead of one each.

    A per-symbol loop pays a TLS handshake and a round trip every time; batching
    25 at a time is what makes a 100-symbol scan finish in about a minute.
    """
    out, meta, errors = {}, {}, {}
    symbols = [s.upper() for s in symbols]
    for i in range(0, len(symbols), batch):
        chunk = symbols[i:i + batch]
        qs = ["symbols=%s" % urllib.parse.quote(",".join(chunk)),
              "interval=%s" % interval]
        if date:
            qs.append("date=%s" % date)
        doc = _get("/api/intraday?" + "&".join(qs), timeout=180)
        out.update(doc.get("series") or {})
        meta.update(doc.get("meta") or {})
        errors.update(doc.get("errors") or {})
    return out, meta, errors


def live(symbols):
    """Quotes from NSE's near-real-time feed: {SYM: {...}}."""
    if isinstance(symbols, str):
        symbols = [symbols]
    doc = _get("/api/live?symbols=%s" % urllib.parse.quote(",".join(s.upper() for s in symbols)))
    if isinstance(doc, dict) and "last" in doc:
        return {symbols[0].upper(): doc}
    return doc.get("quotes") or doc.get("symbols") or doc


def depth(symbol):
    return _get("/api/depth/%s" % urllib.parse.quote(symbol.upper()))


def index_series(name, months=12):
    return _get("/api/index/%s?months=%d" % (urllib.parse.quote(name), int(months)))


def market_status():
    return _get("/api/market/status")


def constraints(symbol):
    return _get("/api/constraints/%s" % urllib.parse.quote(symbol.upper()))


def costs(qty, price, product="delivery", exit_price=None, slippage_bps=None):
    qs = ["qty=%s" % qty, "price=%s" % price, "product=%s" % product]
    if exit_price is not None:
        qs.append("exit_price=%s" % exit_price)
    if slippage_bps is not None:
        qs.append("slippage_bps=%s" % slippage_bps)
    return _get("/api/costs/calc?" + "&".join(qs))
