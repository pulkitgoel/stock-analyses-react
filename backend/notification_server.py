#!/usr/bin/env python3.12
"""
Web Push Notification + API Server for Stock Analysis Vault
- GET  /api/analyses           - List all analyses
- GET  /api/analyses/:slug     - Get single analysis metadata
- POST /api/subscribe           - Save push subscription
- POST /api/verify              - Verify subscription exists
- POST /api/unsubscribe         - Remove push subscription
- GET  /api/subscribers         - Count subscribers
- GET  /api/audio-index          - Which article slugs have an audio summary
- GET  /api/audio/:slug          - Stream that audio (Range requests supported)
- POST /api/notify              - Send push notification (X-Auth-Token required)

Runs alongside Nginx on port 8081.
Uses pywebpush for proper Web Push Protocol encryption.
"""

import json
import os
import sys
import time
import datetime as dt
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, unquote, parse_qs

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
log = logging.getLogger('api')

# Audio summaries live in their own module: it streams bytes from Azure Blob
# Storage, and the container SAS it holds must stay server-side. The browser only
# ever sees /api/audio/<slug>, never a signed URL.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import audio_proxy  # noqa: E402
import settings_store  # noqa: E402
import research_queue  # noqa: E402

audio_proxy.set_logger(log)
research_queue.set_logger(log)
# Refresh the audio index in the background so an article view never waits on the
# container probe (a read-only SAS cannot list, so the first build costs one HEAD
# per slug per extension).
audio_proxy.start_warmer()

BASE_DIR = '/var/www/stock-analyses'

# Instrument master, rebuilt daily by ~/.hermes/scripts/instruments-fetch.py from
# NSE's EQUITY_L.csv joined to the public Kite instruments dump. Cached in memory
# and re-read only when the file's mtime changes.
INSTRUMENTS_PATH = os.path.join(BASE_DIR, 'data', 'instruments.json')
_instruments_cache = {'mtime': 0.0, 'doc': None}

# Daily OHLCV, ingested from NSE bhavcopy by ~/.hermes/scripts/ohlcv-ingest.py.
OHLCV_PATH = os.path.join(BASE_DIR, 'data', 'ohlcv.db')
INDICES_PATH = '/mnt/disk2/ohlcv/indices.db'
INTRADAY_PATH = '/mnt/disk2/ohlcv/intraday.db'

# NSE's own quote service (MCP, no auth). Seconds-old exchange data, no broker
# login, no account access. Cached for ten seconds so a page refresh does not
# hammer the exchange endpoint.
NSE_CM_MCP = "https://mcp.nseindia.in/cmmkt/mcp"
_live_cache = {}
LIVE_TTL = 10.0


def depth_summary(depth):
    """Best bid/ask, spread and book imbalance from a five-level book."""
    depth = depth or {}
    bids = [b for b in (depth.get('buy') or []) if (b.get('qty') or 0) > 0]
    asks = [s for s in (depth.get('sell') or []) if (s.get('qty') or 0) > 0]
    best_bid = bids[0]['price'] if bids else None
    best_ask = asks[0]['price'] if asks else None
    spread = round(best_ask - best_bid, 2) if (best_bid and best_ask) else None
    mid = round((best_ask + best_bid) / 2, 2) if (best_bid and best_ask) else None
    bid_qty = sum(b['qty'] for b in bids)
    ask_qty = sum(s['qty'] for s in asks)
    return {
        'best_bid': best_bid, 'best_ask': best_ask,
        'spread': spread,
        'spread_pct': round(spread / mid * 100, 3) if (spread and mid) else None,
        'mid': mid,
        'bid_qty': bid_qty, 'ask_qty': ask_qty,
        'imbalance': (round((bid_qty - ask_qty) / (bid_qty + ask_qty), 3)
                      if (bid_qty + ask_qty) else None),
        'depth_available': bool(bids or asks),
    }


def live_quote(symbol):
    """Best available quote: NSE's own numbers, plus Kite's depth when present."""
    nse = nse_live(symbol)
    kite = kite_live(symbol)
    if nse and kite:
        nse['depth'] = kite.get('depth')
        nse['depth_available'] = kite.get('depth_available')
        nse['buy_qty'] = kite.get('buy_qty')
        nse['sell_qty'] = kite.get('sell_qty')
        nse['kite_as_of'] = kite.get('as_of')
        nse['source'] = 'NSE quote + Kite depth (Azure Function)'
        return nse
    return nse or kite


def nse_index_live(name, timeout=15):
    """Live index level with 52-week range and 1w/1m/1y comparisons."""
    import urllib.request as _ur
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "cm_get_index_quote",
                                  "arguments": {"indexName": name.upper()}}}).encode()
    req = _ur.Request(NSE_CM_MCP, data=body, headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    try:
        with _ur.urlopen(req, timeout=timeout) as resp:
            doc = json.loads(resp.read())
        payload = json.loads((doc.get("result", {}).get("content") or [{}])[0].get("text", ""))
    except Exception as exc:                                  # noqa: BLE001
        log.warning("nse_index_live %s failed: %s", name, exc)
        return None
    x = payload.get("index") or {}
    if not x:
        return None
    cmp_ = x.get("comparisons") or {}
    return {
        "symbol": x.get("indexName"),
        "type": "index",
        "last": x.get("last"),
        "change": x.get("change"),
        "change_pct": x.get("percChange"),
        "open": x.get("open"), "high": x.get("high"), "low": x.get("low"),
        "prev_close": x.get("previousClose"),
        "week52_high": x.get("yearHigh"), "week52_low": x.get("yearLow"),
        "one_week_pct": (cmp_.get("oneWeekAgo") or {}).get("changePct"),
        "one_month_pct": (cmp_.get("oneMonthAgo") or {}).get("changePct"),
        "one_year_pct": (cmp_.get("oneYearAgo") or {}).get("changePct"),
        "as_of": payload.get("nseTimestamp"),
        "served_at": payload.get("updatedAt"),
        "source": "NSE (index quote service, MCP; no login)",
    }


def kite_live(symbol, timeout=8):
    """Live quote with depth from the Azure Kite broker, or None.

    The Function holds the Zerodha credentials; this server only knows a
    market-data key. Falls back to NSE when the token has expired or the
    Function is unreachable, so /api/live never goes dark.
    """
    base = settings_store.get('kite.func_url')
    key = settings_store.get('kite.func_key')
    if not base or not key:
        return None
    import urllib.request as _ur
    import urllib.parse as _up
    url = base.rstrip('/') + '/api/quote?symbols=' + _up.quote(symbol.upper())
    req = _ur.Request(url, headers={'X-Api-Key': key})
    try:
        with _ur.urlopen(req, timeout=timeout) as resp:
            doc = json.loads(resp.read())
        q = (doc.get('quotes') or {}).get(symbol.upper())
        if not q or q.get('last') is None:
            return None
        depth = q.get('depth') or {}
        vol = q.get('volume')
        vol_source = 'kite'
        if not vol:
            # Kite reports zero volume outside a session; the last bhavcopy bar
            # is the session that actually happened.
            try:
                import sqlite3 as _sq
                con = _sq.connect('file:/mnt/disk2/ohlcv/ohlcv.db?mode=ro', uri=True)
                row = con.execute("select volume from ohlcv where symbol=? "
                                  "order by date desc limit 1", (symbol.upper(),)).fetchone()
                con.close()
                if row and row[0]:
                    vol, vol_source = row[0], 'bhavcopy (last session)'
            except Exception:
                pass
        return {
            'symbol': symbol.upper(),
            'last': q.get('last'),
            'change': q.get('change'),
            'change_pct': (round(q['change'] / q['prev_close'] * 100, 2)
                           if q.get('change') is not None and q.get('prev_close') else None),
            'open': q.get('open'), 'high': q.get('high'), 'low': q.get('low'),
            'prev_close': q.get('prev_close'),
            'volume': vol, 'volume_source': vol_source,
            'buy_qty': q.get('buy_qty'), 'sell_qty': q.get('sell_qty'),
            'as_of': q.get('timestamp'),
            'depth_available': bool((depth.get('buy') or depth.get('sell')) and
                                    any((lvl.get('qty') or 0) > 0
                                        for lvl in (depth.get('buy') or []) + (depth.get('sell') or []))),
            'depth': depth,
            'source': 'Kite Connect via Azure Function',
        }
    except Exception as exc:                              # noqa: BLE001
        log.warning('kite_live %s failed: %s', symbol, exc)
        return None


def nse_live(symbol):
    """Last price and day stats for one NSE symbol, or None."""
    import time as _t
    import urllib.request as _ur
    sym = symbol.upper()
    hit = _live_cache.get(sym)
    if hit and (_t.time() - hit[0]) < LIVE_TTL:
        return hit[1]
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "cm_get_stock_quote", "arguments": {"symbol": sym}}}).encode()
    req = _ur.Request(NSE_CM_MCP, data=body, headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    try:
        with _ur.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read())
        text = (payload.get("result", {}).get("content") or [{}])[0].get("text", "")
        doc = json.loads(text)
        s = doc.get("stock") or {}
        if not s:
            return None
        out = {
            "symbol": s.get("symbol"),
            "series": s.get("series"),
            "last": s.get("lastTradedPrice"),
            "change": s.get("change"),
            "change_pct": s.get("perChange"),
            "open": s.get("openPrice"),
            "high": s.get("highPrice"),
            "low": s.get("lowPrice"),
            "prev_close": s.get("preClosePrice"),
            "volume": s.get("volume"),
            "value_cr": s.get("value"),
            "week52_high": s.get("fiftyTwoWeekHigh"),
            "week52_low": s.get("fiftyTwoWeekLow"),
            "change_30d_pct": s.get("perChange30d"),
            "as_of": s.get("latestTimestamp"),
            "served_at": doc.get("updatedAt"),
            "source": "NSE (exchange quote service, MCP; no login)",
        }
        # Freshness: an exchange print older than five minutes during a live
        # session means the feed has stalled, and a consumer must know that
        # before acting on the number.
        try:
            import datetime as _dt
            ist = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
            now_ist = _dt.datetime.now(ist)
            market_open = (now_ist.weekday() < 5 and
                           (_dt.time(9, 15) <= now_ist.time() <= _dt.time(15, 30)))
            age = None
            if s.get("latestTimestamp"):
                stamp = _dt.datetime.strptime(s["latestTimestamp"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ist)
                age = int((now_ist - stamp).total_seconds())
            out["age_seconds"] = age
            out["market_open"] = market_open
            out["is_stale"] = bool(market_open and age is not None and age > 300)
        except Exception:                                  # noqa: BLE001
            out["age_seconds"] = None
            out["market_open"] = None
            out["is_stale"] = None
        out["depth_available"] = False
        out["depth_note"] = "Five-level depth requires a broker or licensed feed; no free source exists."

        _live_cache[sym] = (_t.time(), out)
        return out
    except Exception as exc:                              # noqa: BLE001
        log.warning("nse_live %s failed: %s", sym, exc)
        return None


_calendar_cache = {"at": 0, "rows": None}


def _calendar_rows(index="equities", max_age=600):
    """Board-meeting calendar from NSE, cached for ten minutes.

    This is one of the few NSE endpoints that only answers through the stealth
    fetcher; a plain request gets a redirect and a browser gets an HTTP/2 error.
    """
    key = "_calendar_%s" % index
    hit = _calendar_cache.get(key)
    if hit and (time.time() - hit[0]) < max_age:
        return hit[1]
    raw = _obscura("https://www.nseindia.com/api/event-calendar?index=%s" % index)
    rows = []
    if raw:
        try:
            data = json.loads(raw)
        except ValueError:
            data = []
        if isinstance(data, list):
            rows = data
    _calendar_cache[key] = (time.time(), rows)
    return rows


def nse_calendar(start=None, end=None, symbol=None, index="equities", days=30):
    """Upcoming board meetings, with the results dates called out."""
    today = dt.date.today()
    if not start:
        start = today
    if not end:
        end = start + dt.timedelta(days=int(days))
    rows = _calendar_rows(index)
    if not rows and index == "equities":
        rows = _calendar_rows("sme")

    out, seen = [], set()
    for r in rows:
        stamp = (r.get("date") or "").strip()
        try:
            when = dt.datetime.strptime(stamp, "%d-%b-%Y").date()
        except ValueError:
            continue
        if when < start or when > end:
            continue
        sym = (r.get("symbol") or "").strip().upper()
        if symbol and sym != symbol.upper():
            continue
        purpose = (r.get("purpose") or "").strip()
        key = (sym, when.isoformat(), purpose)
        if key in seen:
            continue
        seen.add(key)
        low = purpose.lower()
        kind = ("results" if "financial result" in low else
                "dividend" if "dividend" in low else
                "fund_raising" if ("fund" in low or "rights" in low) else
                "corporate_action" if ("split" in low or "bonus" in low) else
                "other")
        raw_detail = (r.get("bm_desc") or "").strip()
        # NSE sometimes hands back two sentences welded together, e.g.
        # "Preferential BaTo consider Fund Raising". A welded string is worse
        # than no string, so it is dropped and flagged rather than shown clean.
        welded = bool(re.search(r"[a-z][A-Z]", raw_detail))
        out.append({
            "date": when.isoformat(),
            "days_away": (when - today).days,
            "symbol": sym,
            "company": (r.get("company") or "").strip(),
            "purpose": purpose,
            "detail": None if welded else (raw_detail or None),
            "detail_quality": "unreliable" if welded else ("ok" if raw_detail else "absent"),
            "kind": kind,
            "is_results": kind == "results",
            "source": "NSE event calendar",
            "source_url": "https://www.nseindia.com/companies-listing/corporate-filings-event-calendar",
            "filings_url": ("https://www.nseindia.com/companies-listing/"
                            "corporate-filings-announcements?symbol=%s" % sym),
        })
    out.sort(key=lambda x: (x["date"], x["symbol"]))
    return {
        "as_of": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "from": start.isoformat(),
        "to": end.isoformat(),
        "index": index,
        "count": len(out),
        "results_count": sum(1 for x in out if x["is_results"]),
        "source": "NSE event calendar via stealth fetch",
        "note": "Board meetings and results dates from the exchange; a company "
                "can add a meeting at short notice, so re-check the day before.",
        "meetings": out,
    }


_results_cache = {}
_RESULTS_DISK = "/var/www/stock-analyses/results-cache.db"
_RESULTS_TTL = 86400          # quarterly data; a day old is still the latest quarter
_SCREENER_LAST = [0.0]


def _rc_conn():
    import sqlite3 as _sq
    con = _sq.connect(_RESULTS_DISK, timeout=10)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE IF NOT EXISTS results_cache ("
                "symbol TEXT, basis INTEGER, fetched_at REAL, doc TEXT, "
                "PRIMARY KEY (symbol, basis))")
    return con


def _rc_load():
    try:
        con = _rc_conn()
        for sym, basis, ts, doc in con.execute(
                "SELECT symbol, basis, fetched_at, doc FROM results_cache"):
            try:
                _results_cache[(sym, bool(basis))] = (float(ts), json.loads(doc))
            except Exception:                              # noqa: BLE001
                continue
        con.close()
        log.info("results cache loaded: %d symbols", len(_results_cache))
    except Exception as exc:                               # noqa: BLE001
        log.warning("results cache load failed: %s", exc)


def _rc_store(sym, basis, ts, doc):
    try:
        con = _rc_conn()
        con.execute("INSERT OR REPLACE INTO results_cache"
                    " (symbol, basis, fetched_at, doc) VALUES (?,?,?,?)",
                    (sym, 1 if basis else 0, ts, json.dumps(doc)))
        con.commit()
        con.close()
    except Exception as exc:                               # noqa: BLE001
        log.warning("results cache store failed for %s: %s", sym, exc)
# Screener throttles bursts: a 6-name review at 0.8 s spacing came back 429.
# Pace at 3 s, widen on a 429 (to 8 s), narrow on success (floor 2.5 s).
_SCREENER_GAP = [3.0]
_SCREENER_LOCK = __import__("threading").Lock()


def _cells(row_html):
    vals = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, re.S)
    out = []
    for v in vals:
        txt = re.sub(r"<[^>]+>", " ", v)
        txt = txt.replace("&nbsp;", " ").replace("&amp;", "&")
        out.append(re.sub(r"\s+", " ", txt).strip())
    return out


def _screener_one(symbol, quarters=8, consolidated=True):
    """Quarterly results from Screener, which is public for listed companies.

    The exchange tells you when results are due; Screener tells you what they
    were. Both are needed: a date without the numbers is a reminder, not research.
    """
    sym = symbol.upper()
    # Cache the whole series; slice to `quarters` when returning. Keying the
    # cache on the requested count meant one caller's slice was served to all
    # later callers for 30 minutes, and keying it per count multiplied the
    # Screener fetches.
    key = (sym, bool(consolidated))
    hit = _results_cache.get(key)
    # Results change quarterly; a short TTL forced a Screener refetch on every
    # review and Screener throttles after ~2 quick hits. A day, plus disk
    # persistence, keeps repeat requests instant across restarts.
    if hit and (time.time() - hit[0]) < _RESULTS_TTL:
        doc = hit[1]
        if "quarters" in doc:
            doc = dict(doc)
            doc["quarters"] = doc["quarters"][-int(quarters):]
            doc["count"] = len(doc["quarters"])
        return doc
    path = "consolidated/" if consolidated else ""
    url = "https://www.screener.in/company/%s/%s" % (urllib.parse.quote(sym), path)
    # Screener throttles bursts. Pace requests and retry a 429 before giving up:
    # a 502 that hides an upstream 429 makes a scan look like a data failure.
    with _SCREENER_LOCK:
        wait = _SCREENER_GAP[0] - (time.time() - _SCREENER_LAST[0])
        if wait > 0:
            time.sleep(wait)
        _SCREENER_LAST[0] = time.time()
    html, last_exc = None, None
    for attempt in (1, 2, 3):
        try:
            html = urllib.request.urlopen(
                urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}),
                timeout=30).read().decode("utf-8", "ignore")
            _SCREENER_GAP[0] = max(2.5, _SCREENER_GAP[0] * 0.9)
            break
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code == 404:
                return {"symbol": sym, "status": 404, "usable": False,
                        "failure_class": "not_found", "retryable": False,
                        "error": "unknown symbol on Screener",
                        "hint": "the Screener slug may differ from the NSE symbol",
                        "url": url}
            if exc.code == 429 and attempt < 3:
                _SCREENER_GAP[0] = min(_SCREENER_GAP[0] * 1.5, 8.0)
                time.sleep(4.0 * attempt)
                continue
            if exc.code == 429:
                return {"symbol": sym, "status": 429, "usable": False,
                        "failure_class": "throttled",
                        "retryable": True,
                        "error": "screener is rate-limiting (upstream 429)",
                        "retry_after_seconds": 30, "url": url}
            return {"symbol": sym, "status": 502, "usable": False,
                    "failure_class": "upstream", "retryable": True,
                    "error": "screener upstream error: HTTP %s" % exc.code, "url": url}
        except Exception as exc:                          # noqa: BLE001
            last_exc = exc
            break
    if html is None:
        return {"symbol": sym, "status": 502, "usable": False,
                "failure_class": "upstream", "retryable": True,
                "error": "screener fetch failed: %s" % last_exc, "url": url}
    m = re.search(r'<section[^>]*id="quarters".*?</section>', html, re.S)
    if not m:
        return {"symbol": sym, "status": 404, "usable": False,
                "failure_class": "not_found",
                "error": "no quarterly table on the page",
                "hint": "the Screener slug may differ from the NSE symbol",
                "url": url}

    section = m.group(0)
    heads = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", section, re.S):
        cells = _cells(row)
        if not cells:
            continue
        if not heads and any(re.match(r"^[A-Z][a-z]{2} \d{4}", c) for c in cells[1:]):
            # Some pages suffix each column with " (S)" or " (C)" for standalone
            # or consolidated; strip it so the period label is clean.
            heads = [re.sub(r"\s*\([A-Z]\)\s*$", "", c).strip()
                     for c in cells[1:] if re.match(r"^[A-Z][a-z]{2} \d{4}", c)]
            continue
    rows = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", section, re.S):
        cells = _cells(row)
        if len(cells) < 2:
            continue
        label = cells[0].replace("\u00a0", " ").strip()
        if not label or label.lower().startswith("raw pdf"):
            continue
        vals = cells[1:]
        if len(vals) >= len(heads) > 0:
            rows[label] = vals[-len(heads):]

    def pick(*names):
        for n in names:
            for label, vals in rows.items():
                if label.lower().startswith(n.lower()):
                    return vals
        return None

    def num(v):
        try:
            return float(v.replace(",", "").replace("%", "").strip())
        except (ValueError, AttributeError):
            return None

    series = {
        "sales": pick("Sales", "Revenue"),
        "expenses": pick("Expenses"),
        "operating_profit": pick("Operating Profit"),
        "opm_pct": pick("OPM"),
        "net_profit": pick("Net Profit"),
        "eps": pick("EPS"),
    }
    out = []
    for i, period in enumerate(heads):
        item = {"period": period}
        for name, vals in series.items():
            item[name] = num(vals[i]) if vals and i < len(vals) else None
        out.append(item)
    if not out:
        # The table existed but no period row was matched: do not cache or
        # return an empty 200, which reads as "no results" rather than a parse gap.
        return {"symbol": sym, "status": 502, "usable": False,
                "failure_class": "parse", "retryable": False,
                "error": "quarterly table present but not parsed",
                "hint": "the layout for this company may differ; check the URL",
                "url": url}
    # A results page can stop updating without failing: JUSTDIAL returned six
    # quarters ending Mar 2024 while the stock was still trading daily. An old
    # last quarter is a coverage gap, so it is flagged rather than served as
    # current financial context.
    latest = out[-1]["period"] if out else None
    latest_end = None
    if latest:
        try:
            _m = dt.datetime.strptime(latest, "%b %Y")
            import calendar as _cal
            latest_end = _m.replace(
                day=_cal.monthrange(_m.year, _m.month)[1]).date().isoformat()
        except Exception:
            latest_end = None
    age_days = None
    if latest_end:
        age_days = (dt.datetime.now(dt.timezone.utc).date()
                    - dt.date.fromisoformat(latest_end)).days
    stale = age_days is not None and age_days > 180
    doc = {
        "usable": not stale,
        "failure_class": "stale" if stale else None,
        "retryable": False if stale else None,
        "symbol": sym,
        "as_of": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "latest_period": latest,
        "latest_period_end": latest_end,
        "age_days": age_days,
        "stale": stale,
        "stale_note": (("latest reported quarter is %s, %d days old; older than "
                        "180 days (two quarters) reads as stale" % (latest, age_days))
                       if stale else None),
        "company_url": url,
        "basis": "consolidated" if consolidated else "standalone",
        "count": len(out),
        "source": "Screener quarterly results page",
        "units": {"sales": "Rs crore", "expenses": "Rs crore",
                  "operating_profit": "Rs crore", "opm_pct": "percent",
                  "net_profit": "Rs crore", "eps": "Rs per share"},
        "basis_note": ("Screener reports net profit after tax but before minority "
                       "interest. For banks and holding companies this can differ "
                       "from profit attributable to owners by a few percent; the "
                       "exchange filing is the authority on the headline number."),
        "quarters": out,
    }
    _results_cache[key] = (time.time(), doc)
    _rc_store(sym, consolidated, _results_cache[key][0], doc)
    sliced = dict(doc)
    sliced["quarters"] = doc["quarters"][-int(quarters):]
    sliced["count"] = len(sliced["quarters"])
    return sliced


_RESULTS_INFLIGHT = {}
_RESULTS_INFLIGHT_LOCK = __import__("threading").Lock()


def _screener_shared(symbol, quarters=8, consolidated=True):
    """One Screener fetch per (symbol, basis) even if several clients ask twice."""
    sym = symbol.upper()
    k = (sym, bool(consolidated))
    with _RESULTS_INFLIGHT_LOCK:
        ev = _RESULTS_INFLIGHT.get(k)
        owner = ev is None
        if owner:
            ev = __import__("threading").Event()
            _RESULTS_INFLIGHT[k] = ev
    if owner:
        try:
            return _screener_one(symbol, quarters, consolidated)
        finally:
            with _RESULTS_INFLIGHT_LOCK:
                _RESULTS_INFLIGHT.pop(k, None)
            ev.set()
    ev.wait(45)
    hit = _results_cache.get(k)
    if hit and "quarters" in hit[1]:
        doc = dict(hit[1])
        doc["quarters"] = doc["quarters"][-int(quarters):]
        doc["count"] = len(doc["quarters"])
        return doc
    return _screener_one(symbol, quarters, consolidated)


_RESULTS_Q = __import__("queue").Queue()
_RESULTS_Q_SET = set()
_RESULTS_Q_LOCK = __import__("threading").Lock()


def queue_results_symbol(sym, basis=True):
    """Add a symbol to the Screener fetch queue (deduped)."""
    k = (str(sym).upper(), bool(basis))
    with _RESULTS_Q_LOCK:
        if k in _RESULTS_Q_SET:
            return False
        _RESULTS_Q_SET.add(k)
    _RESULTS_Q.put(k)
    return True


def _results_fetch_worker():
    while True:
        sym, basis = _RESULTS_Q.get()
        try:
            _screener_shared(sym, 13, basis)
        except Exception as exc:                           # noqa: BLE001
            log.info("results queue fetch failed for %s: %s", sym, exc)
        finally:
            with _RESULTS_Q_LOCK:
                _RESULTS_Q_SET.discard((sym, basis))


def _results_cached(symbol, quarters=8, consolidated=True):
    hit = _results_cache.get((str(symbol).upper(), bool(consolidated)))
    if hit and (time.time() - hit[0]) < _RESULTS_TTL:
        doc = dict(hit[1])
        if "quarters" in doc:
            doc["quarters"] = doc["quarters"][-int(quarters):]
            doc["count"] = len(doc["quarters"])
        return doc
    return None


def screener_results(symbol, quarters=8, consolidated=True, wait=4.0):
    """Consolidated first; if that page has stopped updating, try standalone.

    A cold symbol is queued for a Screener pull and the caller waits briefly.
    Screener allows about two quick hits before 429, so a sweep of hundreds of
    symbols cannot be answered synchronously; rather than hang until the client
    times out, a symbol not ready inside `wait` seconds gets a 202 "warming"
    body telling the caller to retry.
    """
    doc = _results_cached(symbol, quarters, consolidated)
    if doc is None:
        queue_results_symbol(symbol, consolidated)
        deadline = time.time() + float(wait)
        while time.time() < deadline:
            doc = _results_cached(symbol, quarters, consolidated)
            if doc is not None:
                break
            time.sleep(0.2)
    if doc is None:
        return {"symbol": str(symbol).upper(), "status": 202, "usable": False,
                "failure_class": "warming", "retryable": True,
                "retry_after_seconds": 20,
                "error": "quarterly results are being fetched from Screener; "
                         "retry in a few seconds",
                "source": "Screener quarterly results page"}
    if not consolidated or not doc.get("stale"):
        return doc
    alt = _results_cached(symbol, quarters, False)
    if alt is None:
        queue_results_symbol(symbol, False)
        deadline = time.time() + float(wait)
        while time.time() < deadline and alt is None:
            time.sleep(0.2)
            alt = _results_cached(symbol, quarters, False)
    if alt and (alt.get("usable") and alt.get("latest_period_end")
            and (doc.get("latest_period_end") or "") < alt["latest_period_end"]):
        alt = dict(alt)
        alt["basis_fallback"] = (
            "consolidated page stopped at %s; served standalone, latest %s"
            % (doc.get("latest_period"), alt.get("latest_period")))
        alt["consolidated_stale"] = True
        return alt
    return doc


_cal_cache = {"mtime": 0, "doc": None}
CALENDAR_PATH = "/var/www/stock-analyses/data/market_calendar.json"


def _market_calendar():
    """Holiday list from disk, reloaded when the file changes."""
    try:
        mtime = os.path.getmtime(CALENDAR_PATH)
    except OSError:
        return {"segments": {}, "session": {}, "special_sessions": []}
    if _cal_cache["doc"] is None or mtime != _cal_cache["mtime"]:
        try:
            with open(CALENDAR_PATH) as fh:
                _cal_cache["doc"] = json.load(fh)
            _cal_cache["mtime"] = mtime
        except (OSError, ValueError):
            return {"segments": {}, "session": {}, "special_sessions": []}
    return _cal_cache["doc"]


def _holiday_map(segment="CM"):
    doc = _market_calendar()
    out = {}
    for h in (doc.get("segments", {}).get(segment) or []):
        try:
            d = dt.datetime.strptime(h["date"], "%d-%b-%Y").date()
        except (ValueError, KeyError):
            continue
        out[d] = h.get("description") or "Market holiday"
    return out


def market_holidays(year=None, segment="CM"):
    year = int(year or dt.date.today().year)
    doc = _market_calendar()
    rows = []
    for h in (doc.get("segments", {}).get(segment) or []):
        try:
            d = dt.datetime.strptime(h["date"], "%d-%b-%Y").date()
        except (ValueError, KeyError):
            continue
        if d.year != year:
            continue
        rows.append({"date": d.isoformat(), "weekday": h.get("weekday"),
                     "description": h.get("description")})
    rows.sort(key=lambda x: x["date"])
    return {
        "as_of": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "year": year, "segment": segment, "count": len(rows),
        "source": doc.get("source"),
        "calendar_generated_at": doc.get("generated_at"),
        "note": "A yearly list plus clock logic, not a daily feed. Re-check the "
                "exchange circulars for one-off session changes.",
        "holidays": rows,
    }


def market_status(segment="CM", now=None, simulated=False):
    """Is the exchange open right now, and when does it next open?

    Getting this wrong is expensive: an order placed at 15:29 on an MIS
    position is a forced square-off, not a trade.
    """
    doc = _market_calendar()
    session = doc.get("session") or {}
    now_ist = (now or dt.datetime.now(dt.timezone.utc)).astimezone(IST)
    today = now_ist.date()
    holidays = _holiday_map(segment)

    def at(hhmm):
        h, m = [int(x) for x in hhmm.split(":")]
        return now_ist.replace(hour=h, minute=m, second=0, microsecond=0)

    pre = at(session.get("pre_open", "09:00"))
    opn = at(session.get("open", "09:15"))
    close = at(session.get("close", "15:30"))
    auction_end = at(session.get("closing_auction_end", "15:40"))
    matching_end = at(session.get("matching_end", "15:45"))
    transition_end = at(session.get("transition_end", "15:50"))
    post_close_end = at(session.get("post_close_end", "16:00"))

    special = None
    for s in (doc.get("special_sessions") or []):
        if s.get("date") == today.isoformat():
            special = s
            break

    reason, phase, is_open = None, "closed", False
    if special:
        opn, close = at(special.get("open", "18:15")), at(special.get("close", "19:15"))
        pre = opn
    if today in holidays and not special:
        phase, reason = "holiday", holidays[today]
    elif today.weekday() >= 5 and not special:
        phase, reason = "weekend", "Saturday" if today.weekday() == 5 else "Sunday"
    elif now_ist < pre:
        phase, reason = "pre_market", "before the pre-open window"
    elif now_ist < opn:
        phase = "pre_open"
    elif now_ist <= close:
        phase, is_open = "open", True
    elif now_ist <= auction_end:
        phase = "closing_auction"
        reason = ("regular trading ended at %s; closing auction for cash stocks "
                  "with derivative contracts" % session.get("close", "15:30"))
    elif now_ist <= matching_end:
        phase, reason = "matching", "closing auction matching until 15:45"
    elif now_ist <= transition_end:
        phase, reason = "transition", "post-auction transition until 15:50"
    elif now_ist <= post_close_end:
        phase, reason = "post_close", "post-close session until 16:00"
    else:
        phase, reason = "closed", "after the post-close session"

    nxt = None
    probe = today
    for _ in range(40):
        special_days = {s.get("date") for s in (doc.get("special_sessions") or [])}
        if (probe.weekday() < 5 or probe.isoformat() in special_days) and probe not in holidays:
            if probe > today:
                nxt = dt.datetime.combine(probe, dt.time(9, 15), tzinfo=IST)
                break
            if now_ist < close:
                nxt = dt.datetime.combine(probe, dt.time(9, 15), tzinfo=IST)
                break
        probe += dt.timedelta(days=1)

    return {
        "as_of": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "now_ist": now_ist.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "date": today.isoformat(),
        "weekday": today.strftime("%A"),
        "segment": segment,
        "is_open": is_open,
        "regular_order_entry": is_open,
        "phase": phase,
        "activity": {
            "pre_market": "exchange closed",
            "pre_open": "pre-open call auction",
            "open": "continuous trading",
            "closing_auction": "closing auction (cash stocks with derivatives)",
            "matching": "closing auction matching",
            "transition": "post-auction transition",
            "post_close": "post-close session",
            "closed": "no exchange activity",
            "weekend": "no exchange activity",
            "holiday": "no exchange activity",
        }.get(phase, phase),
        "reason": reason,
        "contract_note": ("is_open reports continuous regular order entry. The "
                          "closing auction, matching, transition and post-close "
                          "phases are exchange activity but not regular entry; "
                          "after 16:00 nothing is running."),
        "simulated": bool(simulated),
        "special_session": special,
        "session": session,
        "holiday": ({"date": today.isoformat(), "description": holidays[today]}
                    if today in holidays else None),
        "next_open_ist": nxt.strftime("%Y-%m-%dT%H:%M:%S%z") if nxt else None,
        "source": "local calendar from NSE holiday master",
        "calendar_generated_at": doc.get("generated_at"),
    }


_con_cache = {"asm": (0, {}), "gsm": (0, {}), "ban": (0, {}, ""), "rows": (0, {})}


def _instrument_rows():
    """Full instrument records from the local master, cached for a day."""
    hit = _con_cache["rows"]
    if hit[0] and (time.time() - hit[0]) < 86400:
        return hit[1]
    rows = {}
    try:
        with open("/var/www/stock-analyses/data/instruments.json") as fh:
            doc = json.load(fh)
        for i in doc.get("instruments") or []:
            rows[i["symbol"]] = i
    except (OSError, ValueError) as exc:
        log.warning("instrument master unavailable: %s", exc)
    _con_cache["rows"] = (time.time(), rows)
    return rows


def _asm_map():
    hit = _con_cache["asm"]
    if hit[0] and (time.time() - hit[0]) < 3600:
        return hit[1]
    out = {}
    raw = _obscura("https://www.nseindia.com/api/reportASM")
    if raw:
        try:
            doc = json.loads(raw)
        except ValueError:
            doc = {}
        for kind in ("longterm", "shortterm"):
            for r in (doc.get(kind) or {}).get("data") or []:
                sym = (r.get("symbol") or "").upper()
                if sym:
                    out[sym] = {"framework": kind, "stage": r.get("asmSurvIndicator"),
                                "since": r.get("asmTime"),
                                "company": r.get("companyName")}
    _con_cache["asm"] = (time.time(), out)
    return out


def _gsm_map():
    hit = _con_cache["gsm"]
    if hit[0] and (time.time() - hit[0]) < 3600:
        return hit[1]
    out = {}
    raw = _obscura("https://www.nseindia.com/api/reportGSM")
    if raw:
        try:
            rows = json.loads(raw)
        except ValueError:
            rows = []
        for r in rows if isinstance(rows, list) else []:
            sym = (r.get("symbol") or "").upper()
            if not sym:
                continue
            raw_stage = r.get("gsmStage")
            out[sym] = {"stage": _gsm_stage(r.get("survDesc"), r.get("survCode"), raw_stage),
                        "stage_code": raw_stage,
                        "since": r.get("gsmTime"),
                        "code": r.get("survCode"), "description": r.get("survDesc"),
                        "company": r.get("companyName")}
    _con_cache["gsm"] = (time.time(), out)
    return out


def _ban_map():
    hit = _con_cache["ban"]
    if hit[0] and (time.time() - hit[0]) < 3600:
        return hit[1], hit[2]
    url = "https://nsearchives.nseindia.com/content/fo/fo_secban.csv"
    text = ""
    try:
        text = urllib.request.urlopen(
            urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}),
            timeout=25).read().decode("utf-8", "ignore")
    except Exception:                                     # noqa: BLE001
        text = _obscura(url) or ""
    names, trade_date = {}, ""
    if text and "Ban" in text[:200]:
        head = text.splitlines()[0]
        m = re.search(r"(\d{2}-[A-Z]{3}-\d{4})", head)
        trade_date = m.group(1) if m else ""
        for tok in re.findall(r"\b([A-Z0-9&-]{2,20})\b", text):
            if tok in ("BAN", "FOR", "TRADE", "DATE", "SECURITIES", "IN", "THE"):
                continue
            if re.match(r"^\d{2}-[A-Z]{3}-\d{4}$", tok) or tok.isdigit():
                continue
            names[tok] = trade_date
    _con_cache["ban"] = (time.time(), names, trade_date)
    return names, trade_date


def kite_quote(symbol):
    """One quote from the Azure Kite function, or None if it cannot answer."""
    base = settings_store.get('kite.func_url')
    key = settings_store.get('kite.func_key')
    if not base or not key:
        return None, "kite function not configured"
    url = "%s/api/quote?symbols=NSE:%s" % (base.rstrip('/'), urllib.parse.quote(symbol.upper()))
    try:
        raw = urllib.request.urlopen(
            urllib.request.Request(url, headers={"X-Api-Key": key}),
            timeout=20).read().decode("utf-8", "ignore")
        doc = json.loads(raw)
    except Exception as exc:                              # noqa: BLE001
        return None, "kite function unreachable: %s" % str(exc)[:80]
    if doc.get("error"):
        return None, str(doc["error"])[:100]
    q = (doc.get("quotes") or {}).get(symbol.upper())
    if not q:
        return None, "symbol not in the kite response"
    return q, None


def _esm_map():
    hit = _con_cache.get("esm")
    if hit and (time.time() - hit[0]) < 3600:
        return hit[1]
    out = {}
    raw = _obscura("https://www.nseindia.com/api/reportESM")
    if raw:
        try:
            rows = json.loads(raw)
        except ValueError:
            rows = []
        for r in rows if isinstance(rows, list) else []:
            sym = (r.get("symbol") or "").upper()
            if not sym:
                continue
            out[sym] = {"stage": r.get("esmSurvIndicator"), "since": r.get("esmTime"),
                        "code": r.get("survCode"), "description": r.get("survDesc"),
                        "company": r.get("companyName")}
    _con_cache["esm"] = (time.time(), out)
    return out


def _gsm_stage(desc, code, raw_stage):
    """The GSM framework has four stages; the feed's gsmStage is a serial code."""
    for text in (desc or "", code or ""):
        m = re.search(r"GSM\s*(?:-|stage)?\s*(IV|III|II|I|0)\b", text, re.I)
        if m:
            return m.group(1).upper()
    return None


def constraints(symbol, product="cash"):
    """Everything that can affect an order, per product.

    Two facts are kept apart on purpose: whether the exchange allows the scrip
    to be traded at all, and whether our broker can route an order for it. They
    fail independently, and conflating them is how a symbol looks tradable when
    it is not.
    """
    sym = symbol.upper()
    product = (product or "cash").lower()
    if product not in ("cash", "fno"):
        product = "cash"
    rows = _instrument_rows()
    inst = rows.get(sym)
    asm = _asm_map().get(sym)
    gsm = _gsm_map().get(sym)
    esm = _esm_map().get(sym)
    bans, ban_date = _ban_map()

    if gsm:
        gsm = dict(gsm)

    series = (inst or {}).get("series")
    delivery_only = series in ("BE", "BZ")
    broker_orderable = bool(inst) and bool(inst.get("tradable")) \
        and inst.get("tick_size") not in (None, "") \
        and inst.get("lot_size") not in (None, "")

    # A missing master record is not the same as an unlisted company. NSE's own
    # surveillance feeds are evidence of listing, so eligibility becomes
    # "unknown" rather than "false" when one of them names the symbol.
    evidence = []
    if asm:
        evidence.append("ASM")
    if esm:
        evidence.append("ESM")
    if gsm:
        evidence.append("GSM")
    if sym in bans:
        evidence.append("F&O ban list")
    if inst:
        status = "ok"
        exchange_eligible = series in ("EQ", "BE", "BZ")
    elif evidence:
        status = "unmapped"
        exchange_eligible = None
    else:
        status = "unknown_symbol"
        exchange_eligible = None

    flags = []

    def flag(code, scope, severity, detail):
        flags.append({"code": code, "scope": scope, "severity": severity,
                      "detail": detail})

    if not inst:
        if evidence:
            flag("UNMAPPED_INSTRUMENT", "both", "block",
                 "absent from our instrument master, but NSE listing is evidenced "
                 "by %s; exchange eligibility is unknown, and the broker has no "
                 "routable record, so no order can be placed through our route"
                 % ", ".join(evidence))
        else:
            flag("UNKNOWN_INSTRUMENT", "both", "block",
                 "no record in the instrument master and no NSE surveillance "
                 "listing; nothing can be confirmed, so it is treated as not "
                 "orderable")
    if series == "BE":
        flag("TRADE_TO_TRADE", "cash", "caution",
             "BE series: 100% delivery, intraday square-off not allowed")
    elif series == "BZ":
        flag("BZ_SERIES", "cash", "caution", "BZ series: delivery only")
    if not broker_orderable and inst:
        flag("BROKER_NOT_ROUTABLE", "both", "block",
             "the exchange may permit this scrip, but the broker has no routable "
             "record for it (not in the instrument dump, or missing tick/lot), so "
             "an order cannot be placed through our route")
    if asm:
        flag("ASM_%s" % (asm.get("stage") or "").replace(" ", "_").upper(),
             "both", "caution",
             "ASM %s (%s framework) since %s: higher margins and tighter bands, "
             "not a prohibition" % (asm.get("stage"), asm.get("framework"),
                                    asm.get("since")))
    if esm:
        flag("ESM_%s" % (esm.get("stage") or "").replace(" ", "_").upper(),
             "both", "restrict",
             "ESM %s since %s: margin and settlement conditions; Stage II adds a "
             "2%% band and periodic call auction" % (esm.get("stage"),
                                                     esm.get("since")))
    if gsm:
        flag("GSM_%s" % (gsm.get("stage") or "").replace(" ", "_").upper(),
             "both", "restrict",
             "GSM %s since %s: %s" % (gsm.get("stage"), gsm.get("since"),
                                      gsm.get("description") or "restricted framework"))
    if sym in bans:
        flag("FNO_BAN", "fno", "block",
             "in the F&O ban list for %s: no new derivative positions, but "
             "offsetting an existing position is allowed; cash equity is "
             "unaffected" % (ban_date or "the next session"))

    def readiness(prod):
        blockers = [f["detail"] for f in flags
                    if f["scope"] in (prod, "both") and f["severity"] == "block"]
        warnings = [f["detail"] for f in flags
                    if f["scope"] in (prod, "both") and f["severity"] != "block"]
        return {"order_ready": not blockers, "blockers": blockers,
                "warnings": warnings}

    ready = {"cash": readiness("cash"), "fno": readiness("fno")}
    quote, kite_err = kite_quote(sym)
    band, band_source = None, None
    if quote and (quote.get("upper_circuit") or quote.get("lower_circuit")):
        band = {"upper": quote.get("upper_circuit"),
                "lower": quote.get("lower_circuit"),
                "last": quote.get("last"),
                "as_of": quote.get("timestamp"),
                "as_of_note": "last trade time reported by the broker",
                "source": "Kite Connect quote"}
        band_source = "kite"

    if band:
        band_note = None
    elif kite_err and "not in the kite response" in kite_err:
        band_note = ("No broker quote exists for this symbol, so no circuit can "
                     "be read; it may be suspended or absent from the broker's "
                     "NSE list.")
    else:
        band_note = ("NSE's circuit endpoint is blocked from this IP and bhavcopy "
                     "carries no bands; the broker feed is the only source. " +
                     (kite_err or ""))

    return {
        "as_of": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "symbol": sym,
        "product": product,
        "status": status,
        "listing_evidence": evidence,
        "exchange_eligible": exchange_eligible,
        "broker_orderable": broker_orderable,
        "instrument": ({
            "name": inst.get("name"), "series": series,
            "isin": inst.get("isin"), "instrument_type": inst.get("instrument_type"),
            "tradable": inst.get("tradable"), "tick_size": inst.get("tick_size"),
            "lot_size": inst.get("lot_size"),
            "delivery_only": delivery_only,
            "intraday_allowed": not delivery_only and bool(inst.get("tradable")),
        } if inst else None),
        "price_band": band,
        "price_band_source": band_source,
        "price_band_note": band_note,
        "asm": asm,
        "gsm": gsm,
        "esm": esm,
        "fno_ban": {"banned": sym in bans, "list_date": ban_date or None,
                    "scope": "derivatives only; cash equity is not restricted"},
        "flags": flags,
        "readiness": ready,
        "order_ready": ready[product]["order_ready"],
        "order_ready_note": ("order_ready is a pre-trade policy screen for the "
                             "requested product, not an exchange ruling. A scrip "
                             "can be orderable while carrying margin or band "
                             "warnings; read 'warnings' as well."),
        "sources": [
            "NSE corporate surveillance (ASM, GSM)",
            "NSE ESM list",
            "NSE F&O ban file",
            "local instrument master",
        ] + (["Kite Connect quote (circuits)"] if band else []),
    }


CHARGES_PATH = "/var/www/stock-analyses/data/broker_charges.json"


def charge_schedule():
    try:
        with open(CHARGES_PATH) as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as exc:
        return {"error": "charge schedule unavailable: %s" % exc}
    doc["as_of"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    doc["note"] = ("A config file, not a data feed. It changes by circular, not by "
                   "day; review monthly and after any exchange circular.")
    return doc


def _leg(amount, side, product, cfg):
    """One execution's statutory and broker charges."""
    turnover = amount
    brokerage = 0.0
    b = cfg.get("brokerage") or {}
    if b.get("type") == "pct_capped":
        brokerage = min(turnover * b.get("pct", 0) / 100, b.get("cap", 20))
        brokerage = max(brokerage, b.get("min", 0))
    elif b.get("type") == "flat":
        brokerage = float(b.get("flat", 0))

    stt = turnover * (cfg["stt"]["buy_pct"] if side == "buy" else cfg["stt"]["sell_pct"]) / 100
    txn = turnover * cfg.get("exchange_txn_pct", 0) / 100
    sebi = turnover * cfg.get("sebi_pct", 0) / 100
    stamp = 0.0
    if side == "buy":
        st = cfg.get("stamp") or {}
        stamp = min(turnover * st.get("buy_pct", 0) / 100,
                    (st.get("cap_per_crore", 0) / 10000000.0) * turnover
                    if st.get("cap_per_crore") else float("inf"))
    gst = (brokerage + sebi + txn) * cfg.get("gst_pct", 18) / 100
    dp = float(cfg.get("dp_charge_per_scrip") or 0) if side == "sell" else 0.0

    total = brokerage + stt + txn + sebi + stamp + gst + dp
    return {
        "side": side, "turnover": round(turnover, 2),
        "brokerage": round(brokerage, 2), "stt": round(stt, 2),
        "exchange_txn": round(txn, 2), "sebi": round(sebi, 2),
        "stamp": round(stamp, 2), "gst": round(gst, 2), "dp": round(dp, 2),
        "total": round(total, 2),
    }


def costs_calc(qty, price, product="delivery", side="buy", exit_price=None,
               slippage_bps=None):
    """Round-trip cost and the move needed to break even.

    Slippage is applied to both legs and reported separately, because it is an
    assumption: until live fills exist there is no measured number. A backtest
    that ignores it is optimistic by that amount.
    """
    sched = charge_schedule()
    if "error" in sched:
        return sched
    products = sched.get("products") or {}
    key = (product or "delivery").lower()
    if key not in products:
        return {"error": "unknown product", "products": sorted(products)}
    cfg = products[key]

    qty = float(qty)
    price = float(price)
    exit_price = float(exit_price) if exit_price else price
    bps = sched["slippage"]["default_bps"] if slippage_bps is None else float(slippage_bps)

    legs = [_leg(qty * price, "buy", key, cfg)]
    legs.append(_leg(qty * exit_price, "sell", key, cfg))

    gross = qty * (exit_price - price)
    charges = sum(l["total"] for l in legs)
    turnover = qty * price + qty * exit_price
    slip = turnover * bps / 10000.0
    net = gross - charges - slip

    return {
        "as_of": sched["as_of"],
        "symbol": None,
        "product": key, "label": cfg.get("label"),
        "quantity": qty, "entry": price, "exit": exit_price,
        "legs": legs,
        "gross_pnl": round(gross, 2),
        "charges_total": round(charges, 2),
        "slippage_bps": bps,
        "slippage_cost": round(slip, 2),
        "net_pnl": round(net, 2),
        "cost_pct_of_turnover": round((charges + slip) / turnover * 100, 4) if turnover else None,
        "breakeven_move_pct": round((charges + slip) / (qty * price) * 100, 4) if qty and price else None,
        "slippage_basis": sched["slippage"]["basis"],
        "source": sched.get("source"),
        "retrieved": sched.get("retrieved"),
    }


_KITE_LAST = {"at": 0.0}
_KITE_PACE = {"gap": 0.35}
_KITE_LOCK = __import__("threading").Lock()


def _live_intraday(symbol, interval="5minute", date=None):
    """Today's bars, fetched on demand, with machine-readable diagnostics.

    Kite throttles bursts, so calls are serialised behind an adaptive gap: widen
    on a 429, narrow on success. Falling back to Yahoo because of our own pacing
    would be a self-inflicted wound, so a 429 is retried, not surrendered to.
    """
    sym = symbol.upper()
    want = date or dt.date.today().isoformat()
    diag = {"kite": {"attempted": False, "bars": 0, "status": "not_tried",
                     "error": None, "attempts": 0, "gap_ms": None},
            "yahoo": {"attempted": False, "bars": 0, "status": "not_tried", "error": None}}

    base = settings_store.get('kite.func_url')
    key = settings_store.get('kite.func_key')
    if base and key:
        diag["kite"]["attempted"] = True
        token = (_instrument_rows().get(sym) or {}).get("instrument_token")
        if token:
            url = ("%s/api/historical?token=%s&symbol=%s&interval=%s&days=2"
                   % (base.rstrip('/'), token, urllib.parse.quote(sym), interval))
        else:
            url = ("%s/api/historical?symbol=%s&interval=%s&days=2"
                   % (base.rstrip('/'), urllib.parse.quote(sym), interval))

        doc, last_exc = None, None
        for attempt in (1, 2, 3):
            with _KITE_LOCK:
                gap = _KITE_PACE["gap"]
                wait = gap - (time.time() - _KITE_LAST["at"])
                if wait > 0:
                    time.sleep(wait)
                _KITE_LAST["at"] = time.time()
            diag["kite"]["attempts"] = attempt
            diag["kite"]["gap_ms"] = int(round(gap * 1000))
            try:
                doc = json.loads(urllib.request.urlopen(
                    urllib.request.Request(url, headers={"X-Api-Key": key}),
                    timeout=25).read().decode("utf-8", "ignore"))
                _KITE_PACE["gap"] = max(0.32, gap * 0.9)
                break
            except Exception as exc:                      # noqa: BLE001
                last_exc = exc
                low = str(exc).lower()
                if "429" in low or "too many requests" in low:
                    _KITE_PACE["gap"] = min(gap * 1.6, 1.5)
                    continue
                break

        if doc is not None:
            out = []
            for c in doc.get("candles") or []:
                try:
                    when = dt.datetime.fromisoformat(str(c.get("date")))
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=IST)
                except ValueError:
                    continue
                if when.astimezone(IST).date().isoformat() != want:
                    continue
                out.append({"ts": when.astimezone(dt.timezone.utc).isoformat(),
                            "open": c.get("open"), "high": c.get("high"),
                            "low": c.get("low"), "close": c.get("close"),
                            "volume": c.get("volume"), "source": "kite"})
            diag["kite"]["bars"] = len(out)
            diag["kite"]["status"] = "ok" if out else "no_current_session_bars"
            if out:
                # Store today's partial bars so the next request (or the batch
                # route) reads them from the archive instead of paying another
                # Kite round trip. The evening capture overwrites them whole.
                if interval == "5minute":
                    try:
                        import sqlite3 as _sq
                        con = _sq.connect(INTRADAY_PATH, timeout=10)
                        con.executemany(
                            "INSERT OR REPLACE INTO bars (symbol, interval, ts, open,"
                            " high, low, close, volume, source) VALUES (?,?,?,?,?,?,?,?,?)",
                            [(sym, "5m", b["ts"], b["open"], b["high"], b["low"],
                              b["close"], b["volume"], "kite") for b in out])
                        con.commit()
                        con.close()
                    except Exception as exc:               # noqa: BLE001
                        log.warning("live store failed for %s: %s", sym, exc)
                note_live_fetch(sym, True)
                return out, diag
        else:
            diag["kite"]["status"] = "error"
            diag["kite"]["error"] = str(last_exc)[:120]
            log.info("live_intraday kite failed for %s: %s", sym, last_exc)
    else:
        diag["kite"]["status"] = "not_configured"

    diag["yahoo"]["attempted"] = True
    try:
        url = ("https://query1.finance.yahoo.com/v8/finance/chart/%s.NS"
               "?range=1d&interval=5m" % urllib.parse.quote(sym))
        doc = json.loads(urllib.request.urlopen(
            urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}),
            timeout=20).read().decode("utf-8", "ignore"))
        res = ((doc.get("chart") or {}).get("result") or [None])[0]
        out = []
        if res:
            q = (res.get("indicators") or {}).get("quote") or [{}]
            q = q[0] if q else {}
            for i, ts in enumerate(res.get("timestamp") or []):
                def cell(key):
                    arr = q.get(key) or []
                    return arr[i] if i < len(arr) else None
                if None in (cell("open"), cell("high"), cell("low"), cell("close")):
                    continue
                when = dt.datetime.fromtimestamp(ts, dt.timezone.utc)
                if when.astimezone(IST).date().isoformat() != want:
                    continue
                out.append({"ts": when.isoformat(), "open": cell("open"),
                            "high": cell("high"), "low": cell("low"),
                            "close": cell("close"), "volume": cell("volume"),
                            "source": "yahoo"})
        diag["yahoo"]["bars"] = len(out)
        diag["yahoo"]["status"] = "ok" if out else "empty"
        note_live_fetch(sym, True)
        return out, diag
    except Exception as exc:                              # noqa: BLE001
        diag["yahoo"]["status"] = "error"
        diag["yahoo"]["error"] = str(exc)[:120]
        log.info("live_intraday yahoo failed for %s: %s", sym, exc)
    note_live_fetch(sym, False)
    return [], diag


_LIVE_CACHE: dict = {}
_LIVE_CACHE_LOCK = __import__("threading").Lock()


def live_intraday(symbol, interval="5minute", date=None):
    """45-second cache over the live fetch.

    Five-minute bars only change every five minutes, so a short cache is
    harmless — and it makes the repeated batch polls a client sends while
    retrying (every ~15 s) instant instead of re-paying 25 Kite round trips.
    """
    key = (str(symbol).upper(), interval, date or "")
    with _LIVE_CACHE_LOCK:
        hit = _LIVE_CACHE.get(key)
    if hit and (time.time() - hit[0]) < 45:
        return hit[1], hit[2]
    bars, diag = _live_intraday(symbol, interval, date)
    with _LIVE_CACHE_LOCK:
        _LIVE_CACHE[key] = (time.time(), bars, diag)
    return bars, diag


def kite_today_bar(symbol):
    """Kite's daily candle for the running session: OHLC and volume so far.

    Kite publishes no delivery data at all, so those fields stay null until the
    bhavcopy file lands in the evening.
    """
    sym = symbol.upper()
    base = settings_store.get('kite.func_url')
    key = settings_store.get('kite.func_key')
    if not base or not key:
        return None, "kite function not configured"
    token = (_instrument_rows().get(sym) or {}).get("instrument_token")
    q = "token=%s&symbol=%s" % (token, urllib.parse.quote(sym)) if token else \
        "symbol=%s" % urllib.parse.quote(sym)
    url = "%s/api/historical?%s&interval=day&days=2" % (base.rstrip('/'), q)
    try:
        doc = json.loads(urllib.request.urlopen(
            urllib.request.Request(url, headers={"X-Api-Key": key}),
            timeout=25).read().decode("utf-8", "ignore"))
    except Exception as exc:                              # noqa: BLE001
        return None, "kite unreachable: %s" % str(exc)[:80]
    today = dt.datetime.now(IST).date().isoformat()
    for c in reversed(doc.get("candles") or []):
        stamp = str(c.get("date") or "")[:10]
        if stamp != today:
            continue
        status = market_status("CM")

        # The candle carries no average price; the quote does (intraday VWAP).
        # Its ohlc.close is the PREVIOUS session's close, not today's.
        avg_price = prev_close = None
        try:
            qurl = "%s/api/quote?symbols=NSE:%s" % (base.rstrip('/'),
                                                    urllib.parse.quote(sym))
            qdoc = json.loads(urllib.request.urlopen(
                urllib.request.Request(qurl, headers={"X-Api-Key": key}),
                timeout=15).read().decode("utf-8", "ignore"))
            q = (qdoc.get("quotes") or {}).get(sym) or {}
            avg_price = q.get("average_price")
            # Kite's quote ohlc.close is the PREVIOUS session's close; the
            # running close is last_price, which this endpoint takes from the
            # daily candle instead.
            prev_close = ((q.get("ohlc") or {}).get("close")) or q.get("prev_close")
        except Exception:                                 # noqa: BLE001
            pass

        avg_src = "kite quote average_price (intraday VWAP)" if avg_price is not None else None
        if avg_price is None:
            # NSE publishes traded value and volume; their ratio is the session's
            # volume-weighted average price.
            try:
                n = nse_live(sym) or {}
                if n.get("volume") and n.get("value_cr"):
                    avg_price = round(n["value_cr"] * 1e7 / n["volume"], 2)
                    avg_src = "NSE traded value / volume (session VWAP)"
            except Exception:                             # noqa: BLE001
                pass

        return {
            "date": today,
            "open": c.get("open"), "high": c.get("high"),
            "low": c.get("low"), "close": c.get("close"),
            "volume": c.get("volume"),
            "avg_price": avg_price,
            "prev_close": prev_close,
            "avg_price_source": avg_src,
            "partial": bool(status.get("is_open")) or status.get("phase") in
                       ("pre_open", "closing_auction", "matching", "transition"),
            "delivery_qty": None, "delivery_pct": None,
            "delivery_available": False,
            "source": "Kite Connect daily candle (current session)",
        }, None
    return None, "no bar for today yet"


def backfill_intraday(symbol, date):
    """Fetch one past session's 5-minute bars from Kite and store them.

    The archive only holds symbols the nightly capture knew about. A symbol
    outside that list, or one that was added later, used to return 404 for every
    historical date even though Kite has the bars.
    """
    import sqlite3
    sym = symbol.upper()
    try:
        target = dt.date.fromisoformat(str(date)[:10])
    except ValueError:
        return []
    today = dt.datetime.now(IST).date()
    days = (today - target).days + 3
    if days > 100:
        return []                                  # Kite keeps ~100 days of 5m
    base = settings_store.get('kite.func_url')
    key = settings_store.get('kite.func_key')
    if not base or not key:
        return []
    token = (_instrument_rows().get(sym) or {}).get("instrument_token")
    q = ("token=%s&symbol=%s" % (token, urllib.parse.quote(sym))) if token else \
        ("symbol=%s" % urllib.parse.quote(sym))
    url = "%s/api/historical?%s&interval=5minute&days=%d" % (base.rstrip('/'), q, days)
    with _KITE_LOCK:
        gap = _KITE_PACE["gap"] - (time.time() - _KITE_LAST["at"])
        if gap > 0:
            time.sleep(gap)
        _KITE_LAST["at"] = time.time()
    try:
        doc = json.loads(urllib.request.urlopen(
            urllib.request.Request(url, headers={"X-Api-Key": key}),
            timeout=30).read().decode("utf-8", "ignore"))
    except Exception as exc:                              # noqa: BLE001
        if "429" in str(exc) or "too many" in str(exc).lower():
            _KITE_PACE["gap"] = min(_KITE_PACE["gap"] * 1.6, 1.5)
        return []
    rows = []
    for c in doc.get("candles") or []:
        try:
            when = dt.datetime.fromisoformat(str(c.get("date")))
        except ValueError:
            continue
        if when.astimezone(IST).date() != target:
            continue
        rows.append((sym, "5m", when.astimezone(dt.timezone.utc).isoformat(timespec="seconds"),
                     float(c["open"]), float(c["high"]), float(c["low"]),
                     float(c["close"]), int(c.get("volume") or 0), "kite"))
    if not rows:
        return []
    try:
        con = sqlite3.connect(INTRADAY_PATH, timeout=20)
        con.executemany("INSERT OR REPLACE INTO bars (symbol, interval, ts, open, high,"
                        " low, close, volume, source) VALUES (?,?,?,?,?,?,?,?,?)", rows)
        con.commit()
        con.close()
    except sqlite3.Error as exc:
        log.warning("backfill store failed for %s: %s", sym, exc)
    keys = ("ts", "open", "high", "low", "close", "volume", "source")
    return [dict(zip(keys, r[2:])) for r in rows]


def _obscura(url, timeout=90):
    import subprocess as _sp
    binary = os.path.expanduser("~/.hermes/bin/obscura")
    if not os.path.isfile(binary):
        return None
    try:
        r = _sp.run([binary, "fetch", url], capture_output=True, text=True, timeout=timeout)
    except Exception:                                      # noqa: BLE001
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    body = r.stdout
    start, end = body.find("<body>"), body.rfind("</body>")
    if start != -1 and end != -1:
        import html as _html
        body = _html.unescape(body[start + 6:end])
    return body


_name_cache = {}


_instrument_names = None


def _company_name(symbol):
    """Company name from the local instrument master, else NSE, else the symbol."""
    global _instrument_names
    hit = _name_cache.get(symbol)
    if hit and (time.time() - hit[0]) < 86400:
        return hit[1]
    if _instrument_names is None:
        try:
            with open("/var/www/stock-analyses/data/instruments.json") as fh:
                doc = json.load(fh)
            _instrument_names = {i["symbol"]: i.get("name") or i["symbol"]
                                 for i in doc.get("instruments") or []}
        except Exception as exc:                          # noqa: BLE001
            log.warning("instrument master unavailable: %s", exc)
            _instrument_names = {}
    nm = _instrument_names.get(symbol)
    if nm and nm != symbol:
        _name_cache[symbol] = (time.time(), nm)
        return nm
    name = symbol
    for idx in ("equities", "sme"):
        raw = _obscura("https://www.nseindia.com/api/corporates-corporateActions"
                       "?index=%s&from_date=01-01-2015&to_date=%s&symbol=%s"
                       % (idx, dt.date.today().strftime("%d-%m-%Y"), symbol))
        if not raw:
            continue
        try:
            rows = json.loads(raw)
        except ValueError:
            continue
        if isinstance(rows, list) and rows and rows[0].get("comp"):
            name = rows[0]["comp"].strip()
            break
    _name_cache[symbol] = (time.time(), name)
    return name


def _significant_tokens(name):
    stop = {"limited", "ltd", "inc", "corp", "corporation", "company", "co",
            "the", "and", "of", "india", "industries", "enterprises", "solutions"}
    words = [w.strip(".,()&").lower() for w in name.split()]
    return [w for w in words if len(w) > 2 and w not in stop]


def _mentions(text, name, symbol, tokens):
    """Identity gate: a headline must name this company, not a lookalike."""
    low = (text or "").lower()
    if symbol.lower() in low:
        return True
    if not tokens:
        return True
    hits = [t for t in tokens if t in low]
    if len(tokens) <= 2:
        return len(hits) >= 1
    return len(hits) >= max(2, len(tokens) - 1)


def _rss_items(url, timeout=25):
    import re as _re
    try:
        xml = urllib.request.urlopen(
            urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}),
            timeout=timeout).read().decode("utf-8", "ignore")
    except Exception as exc:                              # noqa: BLE001
        log.info("rss failed %s: %s", url[:60], exc)
        return []
    out = []
    for chunk in _re.findall(r"<item>(.*?)</item>", xml, re.S)[:60]:
        def grab(tag):
            m = _re.search(r"<%s[^>]*>(.*?)</%s>" % (tag, tag), chunk, re.S)
            if not m:
                return ""
            txt = _re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", m.group(1), flags=re.S)
            return _re.sub(r"<[^>]+>", "", txt).strip()
        title, link, pub = grab("title"), grab("link"), grab("pubDate")
        src = grab("source")
        site_m = _re.search(r'<source[^>]+url="([^"]+)"', chunk)
        site = site_m.group(1) if site_m else None
        if not title or not link:
            continue
        when = None
        for fmt in ("%a, %d %b %Y %H:%M:%S %Z", "%a, %d %b %Y %H:%M:%S %z"):
            try:
                when = dt.datetime.strptime(pub, fmt)
                break
            except ValueError:
                continue
        if when and when.tzinfo:
            when = when.astimezone(dt.timezone.utc).replace(tzinfo=None)
        out.append({
            "published_at": when.isoformat() + "Z" if when else None,
            "title": title,
            "url": link,
            "publisher": src or None,
            "publisher_site": site,
        })
    return out


IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

_alias_doc = None


def _entity(symbol):
    """Legal name, aliases and related companies tied to the instrument."""
    global _alias_doc
    if _alias_doc is None:
        try:
            with open("/var/www/stock-analyses/data/entity_aliases.json") as fh:
                _alias_doc = json.load(fh)
        except Exception as exc:                          # noqa: BLE001
            log.warning("alias file unavailable: %s", exc)
            _alias_doc = {}
    return _alias_doc.get(symbol.upper()) or {}


def _publisher_url(title, publisher, site=None, timeout=15):
    """Resolve a Google News redirect to the publisher's own article URL.

    Google's redirect is JavaScript-only, so a plain request cannot follow it.
    We search the exact headline through Tavily and accept a result only when its
    domain matches the publisher the RSS feed named — a mismatched link is worse
    than none.
    """
    if not title:
        return None
    key = settings_store.get("tavily.api_key")
    if not key:
        return None
    clean = re.sub(r"\s+-\s+[^-]{2,40}$", "", title)[:200]
    payload = json.dumps({"api_key": key, "query": clean, "max_results": 6,
                          "search_depth": "basic"}).encode()
    try:
        resp = urllib.request.urlopen(
            urllib.request.Request("https://api.tavily.com/search", data=payload,
                                   headers={"Content-Type": "application/json"}),
            timeout=timeout)
        data = json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception as exc:                              # noqa: BLE001
        log.info("tavily resolve failed: %s", exc)
        return None
    want_dom = ""
    if site:
        want_dom = urllib.parse.urlparse(site).netloc.lower().replace("www.", "")
    results = data.get("results") or []
    if want_dom:
        for r in results:
            dom = urllib.parse.urlparse(r.get("url") or "").netloc.lower().replace("www.", "")
            if dom == want_dom or dom.endswith("." + want_dom):
                return r.get("url")
    want = re.sub(r"[^a-z0-9]", "", (publisher or "").lower())
    if want:
        for r in results:
            dom = re.sub(r"[^a-z0-9]", "",
                         urllib.parse.urlparse(r.get("url") or "").netloc.lower())
            if want in dom or dom in want:
                return r.get("url")
    return None


def _related_hit(title, rel, own_tokens):
    """True only when a headline names the related company's distinctive words.

    "Reliance Industries" and "Reliance Power" share a word, so a shared token
    proves nothing. The related entity must be identified by the words this
    company does not use: power, passenger, vehicles.
    """
    low = (title or "").lower()
    if (rel.get("symbol") or "").lower() and (rel.get("symbol") or "").lower() in low:
        return True
    names = [rel.get("name") or ""] + (rel.get("aliases") or [])
    for nm in names:
        if not nm:
            continue
        distinct = [t for t in _significant_tokens(nm) if t not in own_tokens]
        if distinct and all(t in low for t in distinct):
            return True
    return False


def symbol_news(symbol, limit=25, days=30, name=None, want_canonical=False):
    """Filings first, then headlines, every timestamp in UTC, identity gated."""
    sym = symbol.upper()
    entity = _entity(sym)
    company = name or entity.get("legal_name") or _company_name(sym)
    tokens = _significant_tokens(company)
    aliases = [a for a in (entity.get("aliases") or []) if a]
    own_names = [company] + aliases

    items, related, used = [], [], []
    dropped = 0

    doc = nse_announcements(sym, 100, days)
    for a in doc.get("items") or []:
        local = None
        if a.get("date") and a.get("time"):
            try:
                local = dt.datetime.strptime(a["date"] + " " + a["time"],
                                             "%Y-%m-%d %H:%M").replace(tzinfo=IST)
            except ValueError:
                local = None
        items.append({
            "published_at": (local.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                             if local else None),
            "published_at_ist": local.strftime("%Y-%m-%d %H:%M") if local else None,
            "source_timezone": "Asia/Kolkata",
            "source": "NSE filing",
            "kind": "filing",
            "title": a.get("subject"),
            "url": a.get("pdf") or None,
            "category": a.get("category"),
        })
    if doc.get("count"):
        used.append("NSE announcements")

    query = '"%s" stock' % company
    rss = ("https://news.google.com/rss/search?q=%s&hl=en-IN&gl=IN&ceid=IN:en"
           % urllib.parse.quote(query))
    related_defs = entity.get("related") or []
    for r in _rss_items(rss):
        title = r.get("title") or ""
        r["source"] = r.get("publisher") or "Google News"
        r["kind"] = "news"
        r["source_timezone"] = "UTC"
        if r.get("published_at"):
            try:
                _t = dt.datetime.strptime(r["published_at"], "%Y-%m-%dT%H:%M:%SZ") \
                    .replace(tzinfo=dt.timezone.utc)
                r["published_at_ist"] = _t.astimezone(IST).strftime("%Y-%m-%d %H:%M")
            except ValueError:
                pass
        # Related entities win: "Tata Motors" must not swallow "Tata Motors PV".
        hit = None
        for rel in related_defs:
            if _related_hit(title, rel, tokens):
                hit = rel
                break
        if hit:
            r["related_to"] = hit.get("symbol") or hit.get("name")
            related.append(r)
        elif any(_mentions(title, nm, sym, _significant_tokens(nm)) for nm in own_names):
            r["related_to"] = None
            items.append(r)
        else:
            dropped += 1
    if items:
        used.append("Google News RSS")

    # Resolve publisher URLs for the freshest headlines, in parallel.
    def resolve(batch):
        pool = [x for x in batch if x.get("kind") == "news"][:12] if want_canonical else []
        if not pool:
            return
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=5) as ex:
            got = list(ex.map(lambda x: _publisher_url(x.get("title"),
                                                       x.get("publisher"),
                                                       x.get("publisher_site")), pool))
        for x, u in zip(pool, got):
            x["canonical_url"] = u
            x["canonical_resolved"] = bool(u)

    resolve(items)
    resolve(related)

    def dedupe(batch):
        """Filings dedupe on their document, headlines on their title.

        Two different filings can share a subject line ("...informed the
        Exchange about General Updates"); collapsing them by title silently
        drops real disclosures from the primary record.
        """
        seen, out = set(), []
        for it in batch:
            uk = (it.get("url") or "").split("?")[0].rstrip("/")
            if it.get("kind") == "filing":
                key = uk or ("%s|%s|%s" % (it.get("published_at"), it.get("source"),
                                           (it.get("title") or "")[:80]))
            else:
                key = re.sub(r"[^a-z0-9]+", " ",
                             (it.get("title") or "").lower())[:70].strip() or uk
            if key in seen:
                continue
            seen.add(key)
            out.append(it)
        out.sort(key=lambda x: (x.get("published_at") or ""), reverse=True)
        return out

    merged, related = dedupe(items), dedupe(related)
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=int(days))).date().isoformat()
    merged = [m for m in merged if not m.get("published_at") or m["published_at"][:10] >= cutoff]
    related = [m for m in related if not m.get("published_at") or m["published_at"][:10] >= cutoff]

    # Every filing survives: the limit applies to headlines only, because a
    # combined cap silently truncates the primary record whenever a company is
    # busy (Tata Steel lost half its filings this way).
    filings = [x for x in merged if x.get("kind") == "filing"]
    headlines = [x for x in merged if x.get("kind") != "filing"][:limit]
    merged = sorted(filings + headlines,
                    key=lambda x: (x.get("published_at") or ""), reverse=True)

    doc_out = {
        "as_of": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "symbol": sym,
        "company": company,
        "aliases": aliases,
        "name_resolved": company.upper() != sym,
        "count": len(merged),
        "filing_count": len(filings),
        "headline_count": len(headlines),
        "related_count": len(related[:max(1, limit // 2)]),
        "sources_used": used,
        "identity_filtered_out": dropped,
        "window_days": int(days),
        "timezone": "all timestamps are UTC; published_at_ist is IST for reading",
        "note": "NSE filings are the primary record; headlines are discovery and "
                "must name this company to pass the filter.",
        "items": merged,
        "related_items": related[:max(1, limit // 2)],
    }
    if not merged:
        doc_out["hint"] = ("name could not be resolved for this symbol, so every "
                           "headline failed the identity check; pass ?name= or "
                           "add it to data/entity_aliases.json"
                           if company.upper() == sym else
                           "no filings or headlines inside the window")
    return doc_out

def nse_announcements(symbol, limit=25, days=None):
    """Latest exchange announcements for a symbol, mainboard or SME.

    Corporate actions are a different feed: an announcement tells you what the
    company said, a corporate action tells you what the price series must adjust
    for. This endpoint covers the former.
    """
    sym = symbol.upper()
    rows, source = [], None
    # NSE returns a 2.5 MB blob and can stall without an explicit window; a
    # bounded range comes back in about a second.
    from_date = ((dt.date.today() - dt.timedelta(days=int(days))).strftime("%d-%m-%Y")
                 if days else "01-01-2015")
    to_date = dt.date.today().strftime("%d-%m-%Y")
    for idx in ("equities", "sme"):
        raw = None
        for _try in (1, 2):
            raw = _obscura("https://www.nseindia.com/api/corporate-announcements"
                           "?index=%s&from_date=%s&to_date=%s&symbol=%s"
                           % (idx, from_date, to_date, sym))
            if raw:
                break
            time.sleep(1.0)
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if isinstance(data, list) and data:
            rows = data
            source = "NSE corporate announcements (%s index) via stealth fetch" % idx
            break
    if not rows:
        return {"symbol": sym, "total": 0, "count": 0, "source": None, "announcements": []}

    items = []
    for r in rows:
        stamp = (r.get("an_dt") or "").strip()
        when = None
        try:
            when = dt.datetime.strptime(stamp, "%d-%b-%Y %H:%M:%S")
        except ValueError:
            try:
                when = dt.datetime.strptime(stamp[:11].strip(), "%d-%b-%Y")
            except ValueError:
                pass
        items.append({
            "date": when.date().isoformat() if when else stamp,
            "time": when.strftime("%H:%M") if when else None,
            "subject": (r.get("attchmntText") or "").strip(),
            "category": (r.get("desc") or "").strip(),
            "pdf": (r.get("attchmntFile") or "").strip(),
            "size": (r.get("attFileSize") or "").strip(),
            "_when": when or dt.datetime.min,
        })
    items.sort(key=lambda x: x["_when"], reverse=True)
    if days:
        cutoff = dt.datetime.now() - dt.timedelta(days=int(days))
        items = [i for i in items if i["_when"] >= cutoff]
    for i in items:
        i.pop("_when", None)
    total = len(items)
    return {"symbol": sym, "total": total, "count": len(items),
            "source": source, "items": items}


def parse_action(purpose, mcp_factor=None):
    """Turn an NSE purpose string into a structured, usable action.

    Every consumer needs the same two numbers: how to restate historical prices
    and how to restate historical volume. NSE gives a free-text purpose for SME
    names and sometimes an adjustment factor for the mainboard; this derives both
    and keeps the raw text alongside.
    """
    import re as _re
    text = (purpose or "").strip()
    low = text.lower()
    kind, price_factor, detail = "OTHER", None, {}

    split = _re.search(r"(?:split|sub-?division)[^0-9]*(?:from\s*)?(?:rs\.?|₹)?\s*([\d.]+)"
                       r".*?(?:to)\s*(?:rs\.?|₹)?\s*([\d.]+)", low)
    if split:
        old, new = float(split.group(1)), float(split.group(2))
        if old > 0 and new > 0:
            kind = "SPLIT"
            price_factor = round(new / old, 6)
            detail = {"ratio": "%g:%g" % (old / new, 1), "old_face_value": old,
                      "new_face_value": new}
    if kind == "OTHER" and "consolidation" in low:
        m = _re.search(r"from\s*(?:rs\.?|₹)?\s*([\d.]+)\s*(?:/-)?\s*to\s*(?:rs\.?|₹)?\s*([\d.]+)", low)
        if m:
            old, new = float(m.group(1)), float(m.group(2))
            if old > 0:
                kind = "CONSOLIDATION"
                price_factor = round(new / old, 6)
                detail = {"ratio": "%g:%g" % (new / old, 1), "old_face_value": old,
                          "new_face_value": new}
    if kind == "OTHER" and "bonus" in low:
        b = _re.search(r"(\d+)\s*:\s*(\d+)", low)
        if b:
            new_shares, held = float(b.group(1)), float(b.group(2))
            if new_shares + held > 0:
                kind = "BONUS"
                price_factor = round(held / (new_shares + held), 6)
                detail = {"ratio": "%g:%g" % (new_shares, held)}
    if kind == "OTHER" and ("dividend" in low or "int div" in low
                            or _re.search(r"\bdiv\b", low)):
        kind = "DIVIDEND"
        price_factor = 1.0
        d = _re.search(r"(?:rs\.?|₹)\s*([\d.]+)\s*(?:/-)?\s*per\s*(?:share|sh)\b", low)
        if d:
            detail = {"dividend_per_share": float(d.group(1))}
    if kind == "OTHER" and "rights" in low:
        kind = "RIGHTS"
    if kind == "OTHER" and ("buyback" in low or "buy back" in low or "buy-back" in low):
        kind = "BUYBACK"
    if kind == "OTHER" and "demerger" in low:
        kind = "DEMERGER"
    if kind == "OTHER" and "annual general meeting" in low:
        kind = "AGM"

    factor = mcp_factor if mcp_factor is not None else price_factor
    if factor is None:
        factor = 1.0
    return {
        "type": kind,
        "recognised": kind != "OTHER",
        "price_factor": factor,
        "volume_factor": (round(1 / factor, 6) if factor else 1.0),
        "parsed": bool(detail),
        "detail": detail,
        "derived": mcp_factor is None and price_factor is not None,
    }


_raw_ca_cache = {}


def _clean_date(value):
    """NSE uses "-" for "no date"; that is not a date and must not read as one."""
    v = (value or "").strip()
    if v in ("", "-", "--", "NA", "N.A.", "null", "None"):
        return None
    try:
        return dt.datetime.strptime(v, "%d-%b-%Y").date().isoformat()
    except ValueError:
        return v


def _raw_ca_dates(symbol):
    """ex-date -> record-date from NSE's raw feed, cached for an hour.

    The MCP omits record dates entirely; the raw feed carries them. One stealth
    fetch per symbol per hour is a fair price for filling a field the mainboard
    path leaves null.
    """
    hit = _raw_ca_cache.get(symbol)
    if hit and (time.time() - hit[0]) < 3600:
        return hit[1]
    # Without an explicit from_date/to_date NSE returns only the recent ~20
    # rows; with them it returns the full history, record dates included.
    import datetime as _dt
    start = _dt.date(2010, 1, 1).strftime("%d-%m-%Y")
    end = _dt.date.today().strftime("%d-%m-%Y")
    raw = _obscura("https://www.nseindia.com/api/corporates-corporateActions"
                   "?index=equities&from_date=%s&to_date=%s&symbol=%s"
                   % (start, end, symbol))
    mapping = {}
    if raw:
        try:
            rows = json.loads(raw)
        except ValueError:
            rows = []
        for a in rows:
            ex, rec = (a.get("exDate") or "").strip(), (a.get("recDate") or "").strip()
            if not ex:
                continue
            try:
                ex_iso = dt.datetime.strptime(ex, "%d-%b-%Y").date().isoformat()
            except ValueError:
                ex_iso = ex
            mapping[ex_iso] = _clean_date(rec)
    _raw_ca_cache[symbol] = (time.time(), mapping)
    return mapping


def corporate_actions(symbol, start="2015-01-01", end=None):
    """Corporate actions for one symbol: MCP first, NSE's raw feed for SMEs.

    The MCP covers the mainboard and carries the adjustment factor. NSE's raw
    API splits SME names into a separate index, which is why an SME symbol can
    look action-free when it is not.
    """
    import urllib.request as _ur
    sym = symbol.upper()
    end = end or dt.date.today().isoformat()
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "get_corporate_actions",
                                  "arguments": {"symbol": sym, "fromDate": start,
                                                "toDate": end}}}).encode()
    req = _ur.Request("https://mcp.nseindia.in/bhavcopy/cm/mcp", data=body, headers={
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"})
    out, source = [], None
    try:
        with _ur.urlopen(req, timeout=25) as resp:
            doc = json.loads(resp.read())
        payload = json.loads((doc.get("result", {}).get("content") or [{}])[0].get("text", ""))
        for a in payload.get("actions") or []:
            parsed = parse_action(a.get("purpose"), a.get("adjustmentFactor"))
            out.append({
                "ex_date": a.get("exDate"),
                "record_date": _clean_date(a.get("recDate")),
                "type": (a.get("actionType")
                         if a.get("actionType") not in (None, "", "OTHER") else parsed["type"]),
                "purpose": a.get("purpose"),
                "adjustment_factor": parsed["price_factor"],
                "price_factor": parsed["price_factor"],
                "volume_factor": parsed["volume_factor"],
                "parsed": parsed["parsed"],
                "recognised": parsed["recognised"],
                "detail": parsed["detail"],
                "derived": parsed["derived"],
                "face_value": a.get("faceVal"),
                "source": "NSE MCP get_corporate_actions",
            })
        if out:
            source = "NSE MCP get_corporate_actions"
    except Exception as exc:                               # noqa: BLE001
        log.warning("corporate_actions %s mcp failed: %s", sym, exc)

    # The MCP omits record dates; fill them from the raw feed by ex-date.
    if out and any(not a.get("record_date") for a in out):
        recs = _raw_ca_dates(sym)
        for a in out:
            if not a.get("record_date"):
                a["record_date"] = _clean_date(recs.get(a.get("ex_date")))

    if not out:
        # Mainboard raw feed, then the SME index where Emerge names live.
        for idx in ("equities", "sme"):
            raw = _obscura("https://www.nseindia.com/api/corporates-corporateActions"
                           "?index=%s&symbol=%s" % (idx, sym))
            if not raw:
                continue
            try:
                rows = json.loads(raw)
            except ValueError:
                continue
            for a in rows:
                parsed = parse_action(a.get("subject"))
                out.append({
                    "ex_date": a.get("exDate"),
                    "record_date": _clean_date(a.get("recDate")),
                    "type": parsed["type"],
                    "purpose": a.get("subject"),
                    "adjustment_factor": parsed["price_factor"],
                    "price_factor": parsed["price_factor"],
                    "volume_factor": parsed["volume_factor"],
                    "parsed": parsed["parsed"],
                    "detail": parsed["detail"],
                    "derived": parsed["derived"],
                    "face_value": a.get("faceVal"),
                    "source": "NSE raw corporate actions (%s index) via stealth fetch" % idx,
                })
            if out:
                source = "NSE raw corporate actions (%s index)" % idx
                break

    def _iso(value):
        txt = (value or "").strip()
        if not txt:
            return None
        for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
            try:
                return dt.datetime.strptime(txt, fmt).date().isoformat()
            except ValueError:
                continue
        return txt

    for a in out:
        a["ex_date"] = _iso(a.get("ex_date"))
        if a.get("record_date"):
            a["record_date"] = _iso(a.get("record_date"))
    # Consolidations that reach the market through announcements but never
    # appear in the corporate-action feed (CCAVENUE, Oct 2026). Kept in a file
    # with the announcement URL and flagged as derived rather than exchange-fed.
    try:
        with open("/var/www/stock-analyses/data/corporate_action_announcements.json") as _f:
            _ov = json.load(_f).get(sym) or []
        for a in _ov:
            if any(x.get("ex_date") == a.get("ex_date") and x.get("type") == a.get("type")
                   for x in out):
                continue
            out.append(dict(a))
    except Exception as exc:                               # noqa: BLE001
        log.warning("corporate_action_announcements %s: %s", sym, exc)

    # Feeds return rows outside the requested window; filter locally so the
    # answer matches the question.
    out = [a for a in out if not (start and a.get("ex_date") and a["ex_date"] < str(start))]
    out = [a for a in out if not (end and a.get("ex_date") and a["ex_date"] > str(end))]
    out = sorted(out, key=lambda a: (a.get("ex_date") or ""), reverse=True)
    return {"symbol": sym, "from": start, "to": end, "count": len(out),
            "source": source, "actions": out}


_HEALTH_CACHE = {"at": 0.0, "doc": None}
_HEALTH_LOCK = __import__("threading").Lock()


def data_health():
    """Cached for 10 s: the checks scan the stores, a burst must not repeat them."""
    with _HEALTH_LOCK:
        hit = _HEALTH_CACHE["doc"]
        if hit is not None and time.time() - _HEALTH_CACHE["at"] < 10:
            return hit
    doc = _data_health_compute()
    with _HEALTH_LOCK:
        _HEALTH_CACHE["at"] = time.time()
        _HEALTH_CACHE["doc"] = doc
    return doc


def _data_health_compute():
    """One call that answers: is every dataset current, and if not, what is off.

    Silent ingest failures (expired token, a wrapper that exits 0 with zero
    rows, a date-parse slip) used to surface only in an external audit. This
    checks the local stores against the expected last session.
    """
    import sqlite3 as _sq
    issues, checks = [], {}
    now = dt.datetime.now(IST)
    try:
        cal = json.load(open("/var/www/stock-analyses/data/market_calendar.json"))
        hol = {dt.datetime.strptime(h["date"], "%d-%b-%Y").date().isoformat()
               for h in (cal.get("segments", {}).get("CM") or [])}
        special = {s["date"] for s in (cal.get("special_sessions") or [])}
    except Exception:                                      # noqa: BLE001
        hol, special = set(), set()

    d = now.date()
    # Daily ingests run at 18:45 (bhavcopy) and 19:00 (index) IST, so today's
    # session only becomes "expected" after those have had time to run.
    if now.hour < 19 or (now.hour == 19 and now.minute < 20):
        d -= dt.timedelta(days=1)
    def _prev_session(day):
        dd = day - dt.timedelta(days=1)
        for _ in range(12):
            ds = dd.isoformat()
            if ds in special or (dd.weekday() < 5 and ds not in hol):
                return ds
            dd -= dt.timedelta(days=1)
        return None

    expected = None
    for _ in range(12):
        ds = d.isoformat()
        if ds in special or (d.weekday() < 5 and ds not in hol):
            expected = ds
            break
        d -= dt.timedelta(days=1)
    prior = _prev_session(dt.date.fromisoformat(expected)) if expected else None

    # 1. Daily OHLCV (bhavcopy)
    try:
        con = _sq.connect("file:%s?mode=ro" % OHLCV_PATH, uri=True)
        latest = con.execute("SELECT MAX(date) FROM ohlcv").fetchone()[0]
        n = con.execute("SELECT COUNT(*) FROM ohlcv WHERE date=?", (latest,)).fetchone()[0]
        con.close()
        good = earlier_ok = (latest >= expected and n > 2000)
        checks["ohlcv"] = {"latest": latest, "expected": expected,
                           "rows_latest": n, "ok": good}
        if latest < expected:
            issues.append("ohlcv: latest %s, expected %s" % (latest, expected))
        if n <= 2000:
            issues.append("ohlcv: only %d rows on %s" % (n, latest))
    except Exception as exc:                               # noqa: BLE001
        checks["ohlcv"] = {"ok": False, "error": str(exc)}
        issues.append("ohlcv: %s" % exc)

    # 2. Intraday 5-minute archive
    try:
        con = _sq.connect("file:%s?mode=ro" % INTRADAY_PATH, uri=True)
        # Range predicates on ts use idx_bars_ts; substr(ts,1,10)=? scanned
        # the whole 2.5M-row table on every health check.
        lo = (dt.date.fromisoformat(expected) - dt.timedelta(days=10)).isoformat() \
            if expected else "2000-01-01"
        days = [r[0] for r in con.execute(
            "SELECT DISTINCT substr(ts,1,10) FROM bars WHERE ts >= ?"
            " ORDER BY 1 DESC LIMIT 4", (lo,))]
        per = {}
        for day in days:
            rows = con.execute(
                "SELECT source, COUNT(DISTINCT symbol), COUNT(*) FROM bars"
                " WHERE ts >= ? AND ts <= ? GROUP BY source",
                (day + "T00", day + "T99")).fetchall()
            per[day] = {r[0]: {"symbols": r[1], "bars": r[2]} for r in rows}
        con.close()
        # During market hours the newest date is a partial, live session; the
        # check belongs on the last completed session (expected).
        top = expected if expected in per else (days[0] if days else None)
        kite_syms = ((per.get(top) or {}).get("kite") or {}).get("symbols", 0)
        yahoo_bars = ((per.get(top) or {}).get("yahoo") or {}).get("bars", 0)
        ok = kite_syms >= 500 and yahoo_bars == 0
        checks["intraday"] = {"latest": top, "expected": expected,
                              "sessions": per, "ok": ok}
        if not days:
            issues.append("intraday: empty")
        elif kite_syms < 500:
            issues.append("intraday %s: only %d kite symbols" % (top, kite_syms))
        elif yahoo_bars:
            issues.append("intraday %s: %d yahoo bars mixed in" % (top, yahoo_bars))
    except Exception as exc:                               # noqa: BLE001
        checks["intraday"] = {"ok": False, "error": str(exc)}
        issues.append("intraday: %s" % exc)

    # 3. Index store coverage against bhavcopy sessions
    try:
        a = _sq.connect("file:%s?mode=ro" % OHLCV_PATH, uri=True)
        b = _sq.connect("file:%s?mode=ro" % INDICES_PATH, uri=True)
        od = {r[0] for r in a.execute("SELECT DISTINCT date FROM ohlcv")}
        idt = {r[0] for r in b.execute("SELECT DISTINCT date FROM index_daily")}
        a.close(); b.close()
        missing = sorted(od - idt)
        latest_idx = max(idt) if idt else None
        ok = (not missing) and latest_idx >= expected
        checks["indices"] = {"latest": latest_idx, "expected": expected,
                             "missing_vs_ohlcv": len(missing),
                             "missing_sample": missing[:5], "ok": ok}
        if missing:
            issues.append("indices: %d sessions missing vs bhavcopy (%s)"
                          % (len(missing), ", ".join(missing[:3])))
        if latest_idx < expected:
            issues.append("indices: latest %s, expected %s" % (latest_idx, expected))
    except Exception as exc:                               # noqa: BLE001
        checks["indices"] = {"ok": False, "error": str(exc)}
        issues.append("indices: %s" % exc)

    # 4. Instrument master
    try:
        inst = json.load(open("/var/www/stock-analyses/data/instruments.json"))
        rows = inst.get("instruments") if isinstance(inst, dict) else inst
        checks["instruments"] = {"count": len(rows or []),
                                 "mtime": dt.datetime.fromtimestamp(
                                     os.path.getmtime("/var/www/stock-analyses/data/instruments.json"),
                                     dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                 "ok": len(rows or []) > 2000}
        if len(rows or []) <= 2000:
            issues.append("instruments: only %d rows" % len(rows or []))
    except Exception as exc:                               # noqa: BLE001
        checks["instruments"] = {"ok": False, "error": str(exc)}
        issues.append("instruments: %s" % exc)

    # 5. FII/DII state
    try:
        fii = json.load(open(os.path.expanduser("~/.hermes/state/fii-dii.json")))
        last = sorted(fii.keys())[-1] if fii else None
        try:
            last_iso = dt.datetime.strptime(last, "%d-%b-%Y").date().isoformat()
        except Exception:                                  # noqa: BLE001
            last_iso = None
        # Provisional flows for a session land the next morning, so one-session
        # lag (the weekend case) is current, not a failure.
        ok = last_iso in (expected, prior)
        checks["fii_dii"] = {"latest": last, "latest_iso": last_iso,
                             "expected": expected, "ok": ok}
        if expected and not ok:
            issues.append("fii-dii: latest %s, expected %s or %s"
                          % (last, expected, prior))
    except Exception as exc:                               # noqa: BLE001
        checks["fii_dii"] = {"ok": False, "error": str(exc)}
        issues.append("fii-dii: %s" % exc)

    # 6. Broker token (only matters for exchange-grade intraday / depth)
    try:
        base = (settings_store.get("kite.func_url") or "").rstrip("/")
        key = settings_store.get("kite.func_key") or ""
        doc = json.loads(urllib.request.urlopen(
            urllib.request.Request(base + "/api/status", headers={"X-Api-Key": key}),
            timeout=10).read())
        present = bool(doc.get("token_present"))
        checks["kite_token"] = {"present": present,
                                "set_at": doc.get("set_at"), "ok": present}
        if not present:
            issues.append("kite token: expired — intraday falls back to Yahoo")
    except Exception as exc:                               # noqa: BLE001
        checks["kite_token"] = {"ok": None, "error": str(exc)[:120]}

    return {"as_of": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "expected_session": expected,
            "status": "ok" if not issues else "degraded",
            "healthy": not issues,
            "issues": issues,
            "checks": checks}


def mcp_index_snapshot(date=None):
    """All index closes for a session, straight from NSE's MCP."""
    import urllib.request as _ur
    args = {"date": date} if date else {}
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "get_index_snapshot", "arguments": args}}).encode()
    req = _ur.Request("https://mcp.nseindia.in/bhavcopy/cm/mcp", data=body, headers={
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"})
    try:
        with _ur.urlopen(req, timeout=30) as resp:
            doc = json.loads(resp.read())
        payload = json.loads((doc.get("result", {}).get("content") or [{}])[0].get("text", ""))
    except Exception as exc:                                  # noqa: BLE001
        log.warning("mcp_index_snapshot failed: %s", exc)
        return None, []
    rows = [{
        "name": b.get("indexName"), "open": b.get("open"), "high": b.get("high"),
        "low": b.get("low"), "close": b.get("close"),
        "points_change": b.get("pointsChange"), "change_pct": b.get("pctChange"),
        "volume": b.get("volume"), "turnover_cr": b.get("turnoverCr"),
        "pe": b.get("pe"), "pb": b.get("pb"), "div_yield": b.get("divYield"),
    } for b in (payload.get("indices") or [])]
    return payload.get("date"), rows


def mcp_index_history(name, months=12, max_chunks=5):
    """Index history straight from NSE's MCP, 12 months per call.

    No local storage needed: NSE serves the history, paginated by end date.
    Returns bars oldest-first, or [] if the endpoint is unreachable.
    """
    import urllib.request as _ur
    url = "https://mcp.nseindia.in/bhavcopy/cm/mcp"
    end = None
    collected = []
    for _ in range(max_chunks):
        args = {"indexName": name, "months": min(12, months)}
        if end:
            args["endDate"] = end
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "get_index_history", "arguments": args}}).encode()
        req = _ur.Request(url, data=body, headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream"})
        try:
            with _ur.urlopen(req, timeout=30) as resp:
                doc = json.loads(resp.read())
            text = (doc.get("result", {}).get("content") or [{}])[0].get("text", "")
            payload = json.loads(text)
        except Exception as exc:                              # noqa: BLE001
            log.warning("mcp_index_history %s failed: %s", name, exc)
            break
        chunk = payload.get("data") or []
        collected = chunk + collected
        months -= 12
        end = payload.get("next_end_date")
        if months <= 0 or not end or not chunk:
            break
    out = []
    for b in collected:
        out.append({
            "date": b.get("date") or b.get("indexDate"),
            "open": b.get("open"), "high": b.get("high"), "low": b.get("low"),
            "close": b.get("close"), "points_change": b.get("pointsChange"),
            "change_pct": b.get("pctChange"), "volume": b.get("volume"),
            "turnover_cr": b.get("turnoverCr"), "pe": b.get("pe"),
            "pb": b.get("pb"), "div_yield": b.get("divYield"),
        })
    return sorted([b for b in out if b.get("date")], key=lambda b: b["date"])


def index_snapshot(date=None):
    """Latest (or specified) close for every published index."""
    import sqlite3 as _sq
    if not os.path.exists(INDICES_PATH):
        return None, []
    try:
        con = _sq.connect("file:%s?mode=ro" % INDICES_PATH, uri=True, timeout=10)
        try:
            day = date or con.execute("SELECT MAX(date) FROM index_daily").fetchone()[0]
            rows = con.execute(
                "SELECT name, open, high, low, close, points_change, change_pct,"
                " volume, turnover_cr, pe, pb, div_yield FROM index_daily"
                " WHERE date = ? ORDER BY name", (day,)).fetchall()
        finally:
            con.close()
    except _sq.Error:
        return None, []
    keys = ("name", "open", "high", "low", "close", "points_change", "change_pct",
            "volume", "turnover_cr", "pe", "pb", "div_yield")
    return day, [dict(zip(keys, r)) for r in rows]


def index_history(name, start=None, end=None, limit=500):
    import sqlite3 as _sq
    if not os.path.exists(INDICES_PATH):
        return []
    clauses = ["LOWER(name) = LOWER(?)"]
    args = [name]
    if start:
        clauses.append("date >= ?")
        args.append(start)
    if end:
        clauses.append("date <= ?")
        args.append(end)
    sql = ("SELECT date, open, high, low, close, points_change, change_pct, pe, pb,"
           " div_yield FROM index_daily WHERE " + " AND ".join(clauses) + " ORDER BY date")
    try:
        con = _sq.connect("file:%s?mode=ro" % INDICES_PATH, uri=True, timeout=10)
        try:
            rows = con.execute(sql, args).fetchall()
        finally:
            con.close()
    except _sq.Error:
        return []
    rows = rows[-limit:]
    keys = ("date", "open", "high", "low", "close", "points_change", "change_pct",
            "pe", "pb", "div_yield")
    return [dict(zip(keys, r)) for r in rows]


def regime(history):
    """Where the index sits against its 50- and 200-day averages.

    A gap-free window is required: 200 sessions must span no more than 320
    calendar days. Without that check a partially backfilled store produces a
    confident but wrong average.
    """
    rows = [b for b in history if b.get("close") is not None]
    closes = [b["close"] for b in rows]
    if len(closes) < 200:
        return {"available": False, "bars": len(closes),
                "note": "needs 200 sessions for a regime call"}
    try:
        import datetime as _dt
        span = (_dt.date.fromisoformat(rows[-1]["date"])
                - _dt.date.fromisoformat(rows[-200]["date"])).days
    except (KeyError, ValueError):
        span = None
    if span is None or span > 320:
        return {"available": False, "bars": len(closes), "span_days": span,
                "note": "history has gaps; backfill incomplete, so the averages would be wrong"}
    last = closes[-1]
    sma50 = sum(closes[-50:]) / 50
    sma200 = sum(closes[-200:]) / 200
    above50, above200 = last > sma50, last > sma200
    return {
        "available": True,
        "bars": len(closes),
        "last": round(last, 2),
        "sma50": round(sma50, 2),
        "sma200": round(sma200, 2),
        "above_sma50": above50,
        "above_sma200": above200,
        "regime": ("uptrend" if above50 and above200 else
                   "correction" if not above50 and above200 else
                   "downtrend" if not above200 else "recovery"),
    }


TV_SCAN = "https://scanner.tradingview.com/india/scan"
TV_COLUMNS = ["name", "close", "change", "volume", "RSI", "market_cap_basic", "sector"]


def tv_scan(payload):
    """POST to TradingView's public scanner. Returns parsed JSON or raises."""
    import urllib.request as _url
    body = json.dumps(payload).encode()
    req = _url.Request(TV_SCAN, data=body, headers={
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/126 Safari/537.36"})
    with _url.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def tv_rows(doc):
    out = []
    for item in doc.get("data", []):
        rec = dict(zip(TV_COLUMNS, item.get("d", [])))
        rec["ticker"] = item.get("s", "")
        rec["symbol"] = rec["ticker"].split(":")[-1]
        out.append(rec)
    return out


def _resample(bars, factor):
    """Aggregate 5-minute bars into 15-minute ones (3 per bar)."""
    out = []
    for i in range(0, len(bars), factor):
        chunk = bars[i:i + factor]
        if not chunk:
            continue
        out.append({
            "ts": chunk[0]["ts"],
            "open": chunk[0]["open"],
            "high": max(b["high"] for b in chunk if b.get("high") is not None),
            "low": min(b["low"] for b in chunk if b.get("low") is not None),
            "close": chunk[-1]["close"],
            "volume": sum(b.get("volume") or 0 for b in chunk),
            "source": chunk[0].get("source"),
        })
    return out


def session_grid_missing(bars, day):
    """IST 5-minute slots (09:15-15:25) with no bar.

    Kite publishes no candle for a window with no trades, and on 30 Nov-4 Dec
    F&O stocks stopped continuous trading at 15:15 for the closing auction, so
    their last three slots are empty by design rather than lost.
    """
    import datetime as _dt
    if not day:
        return []
    try:
        have = set()
        for b in bars:
            try:
                have.add(_dt.datetime.fromisoformat(str(b["ts"])).astimezone(IST).strftime("%H:%M"))
            except Exception:                              # noqa: BLE001
                continue
        out = []
        cur = _dt.datetime.strptime(str(day)[:10] + " 09:15", "%Y-%m-%d %H:%M")
        end = _dt.datetime.strptime(str(day)[:10] + " 15:25", "%Y-%m-%d %H:%M")
        while cur <= end:
            hm = cur.strftime("%H:%M")
            if hm not in have:
                out.append(hm)
            cur += _dt.timedelta(minutes=5)
        return out
    except Exception:                                      # noqa: BLE001
        return []


# ---------------------------------------------------------------------------
# Intraday freshness: what is current, what is late, and why.
#
# A candle that is simply not there yet (the warmer has not reached this symbol)
# must not look like a candle that will never exist (no trades in that window),
# and a window that has not closed yet is not missing at all. Every response
# therefore carries the session clock, the last completed slot, the newest
# candle we hold, the bar lag and a status per absent slot.
# ---------------------------------------------------------------------------

_INTERVAL_MIN = {"1m": 1, "5m": 5, "15m": 15}

# Last live pull per symbol: {symbol: {"at": epoch, "ok": bool}}. A slot whose
# window closed before `at` and still has no bar is confirmed no-trade when the
# pull succeeded, an upstream failure when it did not, otherwise pending.
_LIVE_FETCH = {}
_LIVE_FETCH_LOCK = __import__("threading").Lock()


def note_live_fetch(sym, ok):
    with _LIVE_FETCH_LOCK:
        _LIVE_FETCH[str(sym).upper()] = {"at": time.time(), "ok": bool(ok)}


def _session_slots(day, step):
    """Slot start times (IST, naive) for one trading day."""
    d = str(day)[:10]
    cur = dt.datetime.strptime(d + " 09:15", "%Y-%m-%d %H:%M")
    last = dt.datetime.strptime(d + " 15:30", "%Y-%m-%d %H:%M") - dt.timedelta(minutes=step)
    out = []
    while cur <= last:
        out.append(cur)
        cur += dt.timedelta(minutes=step)
    return out


def intraday_freshness(bars, day, symbol=None, step=5):
    """Compare the candles we have with the session clock.

    status is one of:
      current            newest bar is the last completed slot
      refresh_pending    a completed slot has no bar and no pull covered it yet
      confirmed_no_trade a pull completed after the slot closed and Kite had none
      upstream_failure   the pull covering the slot failed
      pre_open           the session has not started (or has no slots yet)
    Slots that have not closed yet are future_candle and never missing.
    """
    now = dt.datetime.now(IST).replace(tzinfo=None)
    day = str(day)[:10]
    slots = _session_slots(day, step)
    out = {
        "as_of_ist": now.strftime("%H:%M:%S"),
        "session": day,
        "interval": "%dm" % step,
        "last_completed_slot_ist": None,
        "last_candle_ist": None,
        "last_completed_candle": None,
        "last_candle": None,
        "lag_bars": 0,
        "status": "pre_open",
        "missing_slots": [],
        "future_candles": {"status": "future_candle", "count": 0,
                           "from_ist": None, "to_ist": None},
    }
    if not slots:
        return out

    have, last_slot = {}, None
    for b in bars or []:
        try:
            t = dt.datetime.fromisoformat(str(b["ts"])).astimezone(IST).replace(tzinfo=None)
        except Exception:                                  # noqa: BLE001
            continue
        s = t.replace(second=0, microsecond=0,
                      minute=(t.minute // step) * step)
        have[s] = b
        if last_slot is None or s > last_slot:
            last_slot = s

    today = now.date().isoformat()
    if day < today:
        completed = slots                          # closed session
    elif day > today:
        completed = []
    else:
        cur = now.replace(second=0, microsecond=0,
                          minute=(now.minute // step) * step) - dt.timedelta(minutes=step)
        completed = [s for s in slots if s <= cur]
    if not completed:
        out["last_candle_ist"] = last_slot.strftime("%H:%M") if last_slot else None
        out["last_candle"] = (bars or [None])[-1] if bars else None
        return out

    last_completed = completed[-1]
    out["last_completed_slot_ist"] = last_completed.strftime("%H:%M")
    out["last_candle_ist"] = last_slot.strftime("%H:%M") if last_slot else None
    out["last_candle"] = (bars or [None])[-1] if bars else None
    if last_completed in have:
        b = dict(have[last_completed])
        b["slot_ist"] = last_completed.strftime("%H:%M")
        out["last_completed_candle"] = b

    fs = _LIVE_FETCH.get(str(symbol).upper()) if symbol else None
    fetched_ist = (dt.datetime.fromtimestamp(fs["at"], IST).replace(tzinfo=None)
                   if fs else None)
    missing, slot_status = [], {}
    for s in completed:
        if s in have:
            continue
        if day < today:
            st = "confirmed_no_trade"          # archive is post-close
        elif fs and fetched_ist and (s + dt.timedelta(minutes=step)) <= fetched_ist:
            st = "confirmed_no_trade" if fs["ok"] else "upstream_failure"
        else:
            st = "refresh_pending"
        missing.append(s)
        slot_status[s] = st
    out["missing_slots"] = [{"slot_ist": s.strftime("%H:%M"), "status": slot_status[s]}
                            for s in missing]
    out["lag_bars"] = sum(1 for s in missing if last_slot is None or s > last_slot)
    if out["lag_bars"] == 0:
        out["status"] = "current"
    else:
        sts = {slot_status[s] for s in missing if last_slot is None or s > last_slot}
        out["status"] = ("refresh_pending" if "refresh_pending" in sts else
                         "upstream_failure" if "upstream_failure" in sts else
                         "confirmed_no_trade")
    future = [s for s in slots if s > last_completed]
    if future:
        out["future_candles"] = {"status": "future_candle", "count": len(future),
                                 "from_ist": future[0].strftime("%H:%M"),
                                 "to_ist": future[-1].strftime("%H:%M")}
    return out


# Refresh queue: a request that sees a lagging symbol asks for it to be pulled
# ahead of the next warm pass. Deduped per symbol per 15 seconds.
_REFRESH_Q = __import__("queue").Queue()
_REFRESH_QUEUED = {}
_REFRESH_LOCK = __import__("threading").Lock()


_DEMAND_UNTIL = {"at": 0.0}


def note_demand():
    """A client request is in flight: the warm pass yields the rate budget."""
    _DEMAND_UNTIL["at"] = time.time() + 3.0


_FETCH_INFLIGHT = {}
_FETCH_INFLIGHT_LOCK = __import__("threading").Lock()


def fetch_shared(sym, interval="5minute", date=None):
    """One live pull per symbol even if several requests ask at once."""
    key = (str(sym).upper(), interval, date or "")
    with _FETCH_INFLIGHT_LOCK:
        ev = _FETCH_INFLIGHT.get(key)
        owner = ev is None
        if owner:
            ev = __import__("threading").Event()
            _FETCH_INFLIGHT[key] = ev
    if owner:
        try:
            return _live_intraday(sym, interval, date)
        finally:
            with _FETCH_INFLIGHT_LOCK:
                _FETCH_INFLIGHT.pop(key, None)
            ev.set()
    ev.wait(25)
    return [], {}


def queue_intraday_refresh(sym, interval="5minute", date=None):
    sym = str(sym).upper()
    now = time.time()
    with _REFRESH_LOCK:
        if now - _REFRESH_QUEUED.get(sym, 0) < 15:
            return False
        _REFRESH_QUEUED[sym] = now
    _REFRESH_Q.put((sym, interval, date))
    return True


_PREWARM_UNIVERSE = {"at": 0.0, "syms": []}


def _results_prewarmer():
    """Keep results warm so a sweep never waits on Screener.

    One symbol at a time, only when the demand queue is empty: holdings first,
    then the whole EQ universe (refreshed when a cached copy is over 20 hours).
    Screener allows about two quick hits before 429, so the pace is deliberate.
    """
    path = os.path.expanduser("~/.hermes/state/results-prewarm.txt")
    while True:
        try:
            if _RESULTS_Q.empty():
                holdings = []
                if os.path.exists(path):
                    holdings = [l.strip().upper() for l in open(path) if l.strip()]
                pick = None
                for s in holdings:
                    hit = _results_cache.get((s, True))
                    if not hit or time.time() - hit[0] > 3600:
                        pick = s
                        break
                if pick is None:
                    if time.time() - _PREWARM_UNIVERSE["at"] > 6 * 3600:
                        try:
                            inst = json.load(
                                open("/var/www/stock-analyses/data/instruments.json"))
                            rows = inst.get("instruments") if isinstance(inst, dict) else inst
                            _PREWARM_UNIVERSE["syms"] = [r["symbol"] for r in (rows or [])
                                                         if r.get("series") == "EQ"]
                        except Exception:                  # noqa: BLE001
                            _PREWARM_UNIVERSE["syms"] = []
                        _PREWARM_UNIVERSE["at"] = time.time()
                    for s in _PREWARM_UNIVERSE["syms"]:
                        hit = _results_cache.get((s, True))
                        if not hit or time.time() - hit[0] > 20 * 3600:
                            pick = s
                            break
                if pick:
                    queue_results_symbol(pick, True)
        except Exception as exc:                           # noqa: BLE001
            log.warning("results prewarmer: %s", exc)
        time.sleep(2)


def _intraday_refresh_worker():
    while True:
        sym, interval, date = _REFRESH_Q.get()
        note_demand()
        try:
            fetch_shared(sym, interval, date)
        except Exception as exc:                           # noqa: BLE001
            log.info("intraday refresh failed for %s: %s", sym, exc)


def _refresh_queued(sym):
    with _REFRESH_LOCK:
        return str(sym).upper() in _REFRESH_QUEUED


def intraday_query(symbol, interval='5m', date=None, limit=500):
    """Bars for one symbol, oldest first. Times are UTC; the caller converts."""
    import sqlite3
    if interval == '15m':
        base = intraday_query(symbol, '5m', date, limit * 3)
        return _resample(base, 3)[-limit:] if base else []
    if not os.path.exists(INTRADAY_PATH):
        return []
    clauses = ["symbol = ?", "interval = ?"]
    args = [symbol.upper(), interval]
    if date:
        clauses.append("substr(ts,1,10) = ?")
        args.append(date)
    else:
        # Undated means "latest session" (as documented), not the last 500 bars
        # across a week: that payload was 7x larger for no extra meaning.
        try:
            con0 = sqlite3.connect("file:%s?mode=ro" % INTRADAY_PATH, uri=True, timeout=10)
            row = con0.execute("SELECT substr(MAX(ts),1,10) FROM bars").fetchone()
            con0.close()
            if row and row[0]:
                clauses.append("substr(ts,1,10) = ?")
                args.append(row[0])
        except sqlite3.Error:
            pass
    sql = ("SELECT ts, open, high, low, close, volume, source FROM bars WHERE "
           + " AND ".join(clauses) + " ORDER BY ts")
    try:
        con = sqlite3.connect("file:%s?mode=ro" % INTRADAY_PATH, uri=True, timeout=10)
        try:
            rows = con.execute(sql, args).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []
    rows = rows[-limit:]
    keys = ("ts", "open", "high", "low", "close", "volume", "source")
    return [dict(zip(keys, r)) for r in rows]

# The chosen source, carried in every response so a consumer never has to guess.
OHLCV_SOURCE = {
    "primary": "NSE bhavcopy (sec_bhavdata_full)",
    "url": "https://archives.nseindia.com/products/content/sec_bhavdata_full_<DDMMYYYY>.csv",
    "why": ("The exchange's own end-of-day file: OHLC, last, previous close, average "
            "price, volume, turnover, trades, delivery quantity and delivery percentage "
            "in one row per symbol, free and authoritative."),
    "alternatives_not_used": {
        "nse_mcp": "Convenient, 3 months per call, but no delivery data and slower to bulk-load.",
        "yahoo": "Unofficial, adjusted, no delivery, missing bars; used only for scanner breadth, never mixed into this store.",
    },
    "refresh": "Backfilled from 2023-01-02; weekdays at 18:45 IST, re-reading the last three sessions.",
}



# ---------------------------------------------------------------------------
# Daily-bar freshness: per-date reasons a symbol has no bar on a session.
# A scanner must be able to tell "the stock did not trade" from "our feed is
# missing". Each reason is derived from stored evidence, never guessed:
#   not_listed          the session is before the security's NSE listing date
#   renamed             the company traded that day under its previous symbol
#   suspended           no exchange bar for 20+ consecutive sessions, resumed later
#   confirmed_no_trade  listed, not suspended, and NSE published no row that day
#   unknown             ingest not complete for the session, or the symbol is
#                       not in the instrument master
# ---------------------------------------------------------------------------
IDENTITIES_PATH = os.path.join(BASE_DIR, 'data', 'symbol_identities.json')
_identities_cache = {'doc': None, 'mtime': 0}
SUSPEND_MIN_SESSIONS = 20
_ohlcv_sessions_has_table = {'v': None}


def load_identities():
    """Symbol identity history (rename chains) kept apart from price adjustments."""
    try:
        mtime = os.path.getmtime(IDENTITIES_PATH)
    except OSError:
        return None
    if _identities_cache['doc'] is None or _identities_cache['mtime'] != mtime:
        try:
            with open(IDENTITIES_PATH) as fh:
                _identities_cache['doc'] = json.load(fh)
            _identities_cache['mtime'] = mtime
        except (OSError, ValueError) as exc:
            log.warning("identities: cannot read %s: %s", IDENTITIES_PATH, exc)
            return None
    return _identities_cache['doc']


def identity_for(symbol):
    """Records where symbol is the current or the previous name, oldest first."""
    doc = load_identities() or {}
    sym = (symbol or "").upper()
    return [r for r in doc.get('identities', [])
            if r.get('symbol') == sym or r.get('previous_symbol') == sym]


def previous_symbol(symbol):
    for r in identity_for(symbol):
        if r.get('symbol') == (symbol or "").upper():
            return r.get('previous_symbol')
    return None


def _instrument_meta(symbol):
    doc = load_instruments() or {}
    for it in doc.get('instruments', []):
        if it.get('symbol') == symbol:
            return it
    return None


def _iso_listing(symbol):
    it = _instrument_meta(symbol)
    if not it:
        return None, None
    ld = (it.get('listing_date') or '').strip()
    iso = None
    if ld:
        try:
            iso = dt.datetime.strptime(ld, '%d-%b-%Y').date().isoformat()
        except ValueError:
            iso = None
    return it, iso


def _ohlcv_sessions(lo, hi):
    """Ingested sessions in a range, newest last, with their ingest audit row."""
    import sqlite3 as _sq
    out = []
    con = _sq.connect("file:%s?mode=ro" % OHLCV_PATH, uri=True, timeout=10)
    try:
        try:
            cur = con.execute(
                "SELECT date, rows, file_bytes, ingested_at, origin, status, source"
                " FROM sessions WHERE date BETWEEN ? AND ? ORDER BY date", (lo, hi))
            for d, n, fb, at, origin, status, src in cur.fetchall():
                out.append({'date': d, 'rows': n, 'file_bytes': fb, 'ingested_at': at,
                            'origin': origin, 'status': status, 'source': src})
        except _sq.Error:
            cur = con.execute("SELECT DISTINCT date FROM ohlcv WHERE date BETWEEN ? AND ? ORDER BY date",
                              (lo, hi))
            for (d,) in cur.fetchall():
                out.append({'date': d, 'rows': None, 'file_bytes': None, 'ingested_at': None,
                            'origin': 'unknown', 'status': 'unknown', 'source': None})
    finally:
        con.close()
    return out


def _expected_sessions(lo, hi):
    """Exchange trading days in a range (weekdays minus NSE holidays + special sessions)."""
    import datetime as _dt
    try:
        with open(os.path.join(BASE_DIR, 'data', 'market_calendar.json')) as fh:
            cal = json.load(fh)
    except (OSError, ValueError):
        return None
    holidays = set()
    for h in (cal.get('segments', {}).get('CM') or []):
        try:
            holidays.add(_dt.datetime.strptime(h.get('date', ''), '%d-%b-%Y').date().isoformat())
        except ValueError:
            pass
    specials = {s.get('date') for s in (cal.get('special_sessions') or []) if s.get('date')}
    try:
        a = _dt.date.fromisoformat(lo)
        b = _dt.date.fromisoformat(hi)
    except (TypeError, ValueError):
        return None
    out = []
    d = a
    while d <= b:
        iso = d.isoformat()
        if iso in specials or (d.weekday() < 5 and iso not in holidays):
            out.append(iso)
        d += _dt.timedelta(days=1)
    return out


def _prev_symbol_dates(sym, lo, hi):
    prev = previous_symbol(sym)
    if not prev:
        return set(), None
    import sqlite3 as _sq
    con = _sq.connect("file:%s?mode=ro" % OHLCV_PATH, uri=True, timeout=10)
    try:
        dates = {r[0] for r in con.execute(
            "SELECT DISTINCT date FROM ohlcv WHERE symbol=? AND date BETWEEN ? AND ?", (prev, lo, hi))}
    except _sq.Error:
        dates = set()
    finally:
        con.close()
    return dates, prev


def _absence_runs(sess_dates, have, listed_from):
    """Runs of 20+ sessions with no bar, restricted to on/after the listing date."""
    runs = []
    i = 0
    while i < len(sess_dates) and listed_from and sess_dates[i] < listed_from:
        i += 1
    while i < len(sess_dates):
        if sess_dates[i] in have:
            i += 1
            continue
        j = i
        while j < len(sess_dates) and sess_dates[j] not in have:
            j += 1
        if j - i >= SUSPEND_MIN_SESSIONS and j < len(sess_dates):
            runs.append((sess_dates[i], sess_dates[j - 1]))
        i = j
    return runs


def ohlcv_freshness(symbols, bars_by_symbol, lo, hi):
    """Sessions block + per-symbol missing-bar reasons for the requested range."""
    sess_rows = _ohlcv_sessions(lo, hi)
    sess_dates = [r['date'] for r in sess_rows]
    ingested = {r['date']: r for r in sess_rows if r.get('status') == 'complete'}

    expected = _expected_sessions(lo, hi)
    last = sess_rows[-1] if sess_rows else None
    # A session can only be "pending" after the newest ingested one: anything
    # older in the expected calendar is a holiday the calendar file does not
    # carry (it only holds the current year), not a missing ingest.
    today = dt.datetime.now(IST).date().isoformat()
    pending = []
    if expected and last:
        pending = [d for d in expected if d > last['date'] and d <= today][:60]
    elif expected and not last:
        pending = [d for d in expected if d <= today][:60]

    status = 'complete' if sess_rows and not pending else ('pending' if pending else 'unknown')

    sessions_block = {
        'from': lo, 'to': hi,
        'ingested_sessions': len(sess_dates),
        'expected_sessions': len(expected) if expected is not None else None,
        'first_ingested': sess_dates[0] if sess_dates else None,
        'last_ingested': sess_dates[-1] if sess_dates else None,
        'ingest_status': status,
        'pending_sessions': pending,
        'last_session': ({'date': last['date'], 'rows': last['rows'], 'file_bytes': last['file_bytes'],
                          'ingested_at': last['ingested_at'], 'origin': last['origin'],
                          'status': last['status'], 'source': last['source']} if last else None),
        'ingested_at_meaning': "UTC when the bhavcopy file was ingested; null for sessions "
                               "backfilled before ingest timestamps were recorded",
        'source': 'NSE bhavcopy (sec_bhavdata_full)',
        'as_of': dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
    }

    missing = {}
    for sym in symbols:
        bars = bars_by_symbol.get(sym) or []
        have = {b['date'] for b in bars}
        _it, listed_from = _iso_listing(sym)
        prev_dates, prev_sym = _prev_symbol_dates(sym, lo, hi)
        runs = _absence_runs(sess_dates, have, listed_from) if listed_from else []
        reasons = {'not_listed': [], 'renamed': [], 'suspended': [],
                   'confirmed_no_trade': [], 'unknown': []}
        for d in pending:
            if d not in have:
                reasons['unknown'].append(d)
        for d in sess_dates:
            if d in have:
                continue
            if _it is None:
                reasons['unknown'].append(d)
            elif d in prev_dates:
                reasons['renamed'].append(d)
            elif listed_from and d < listed_from:
                reasons['not_listed'].append(d)
            elif any(a <= d <= b for a, b in runs):
                reasons['suspended'].append(d)
            else:
                reasons['confirmed_no_trade'].append(d)
        missing[sym] = {
            'listed_on': listed_from,
            'previous_symbol': prev_sym,
            'bar_count': len(bars),
            'first_bar': bars[0]['date'] if bars else None,
            'last_bar': bars[-1]['date'] if bars else None,
            'sessions_without_bar': sum(len(v) for v in reasons.values()),
            'counts': {k: len(v) for k, v in reasons.items()},
            'reasons': reasons,
            'suspension_windows': [{'from': a, 'to': b} for a, b in runs],
            'status': ('no_bar_on_last_session' if (sess_dates and sess_dates[-1] not in have)
                       else ('current' if bars else 'no_bars_in_range')),
        }
    return {'sessions': sessions_block, 'missing': missing}


def ohlcv_query(symbol, start=None, end=None, limit=None, series=None):
    """Bars for one symbol, newest last. Returns [] when the db has nothing."""
    import sqlite3
    if not os.path.exists(OHLCV_PATH):
        return []
    clauses = ["symbol = ?"]
    args = [symbol.upper()]
    if start:
        clauses.append("date >= ?")
        args.append(start)
    if end:
        clauses.append("date <= ?")
        args.append(end)
    if series:
        clauses.append("series = ?")
        args.append(series.upper())
    sql = ("SELECT date, open, high, low, close, last_price, prev_close, avg_price,"
           " volume, turnover_lacs, trades, delivery_qty, delivery_pct, series"
           " FROM ohlcv WHERE " + " AND ".join(clauses) + " ORDER BY date")
    try:
        con = sqlite3.connect("file:%s?mode=ro" % OHLCV_PATH, uri=True, timeout=10)
        try:
            rows = con.execute(sql, args).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []
    keys = ("date", "open", "high", "low", "close", "last_price", "prev_close",
            "avg_price", "volume", "turnover_lacs", "trades", "delivery_qty",
            "delivery_pct", "series")
    out = [dict(zip(keys, r)) for r in rows]
    if not series:
        # The table keeps every series (EQ, BE, T0, SM ...). One canonical bar
        # per session: EQ first, then BE, BZ, RR, SME series, anything else.
        rank = {"EQ": 0, "BE": 1, "BZ": 2, "RR": 3, "SM": 4, "ST": 5}
        best = {}
        for it in out:
            rk = rank.get(it.get("series") or "", 9)
            cur = best.get(it["date"])
            if cur is None or rk < cur[0]:
                best[it["date"]] = (rk, it)
        out = [v[1] for _, v in sorted(best.items())]
    if limit:
        out = out[-limit:]
    return out


def load_instruments():
    try:
        mtime = os.path.getmtime(INSTRUMENTS_PATH)
    except OSError:
        return None
    if _instruments_cache['doc'] is None or _instruments_cache['mtime'] != mtime:
        try:
            with open(INSTRUMENTS_PATH) as fh:
                _instruments_cache['doc'] = json.load(fh)
            _instruments_cache['mtime'] = mtime
        except (OSError, ValueError) as exc:
            log.warning("instruments: cannot read %s: %s", INSTRUMENTS_PATH, exc)
            return None
    return _instruments_cache['doc']
SUBS_FILE = os.path.join(BASE_DIR, 'subscriptions.json')
ANALYSES_FILE = os.path.join(BASE_DIR, 'analyses.json')

# VAPID keys
VAPID_PRIVATE_KEY = "lEjGPLOeT6Wnd5F3hzI1X1TX7KD1GnboDwc-qTufkzc"
VAPID_PUBLIC_KEY = "BIdOd22mLpV5HMsHtmS4uIEl79-zYoJ5b7zpFAGZh000rX_Vx_4MpR9SbnuGUIW4K6YNS17081YMeYayJ1MdUH4"
VAPID_CLAIMS = {"sub": "mailto:pulkitgoel28@gmail.com"}


def load_subs():
    if os.path.exists(SUBS_FILE):
        with open(SUBS_FILE) as f:
            return json.load(f)
    return []


def save_subs(subs):
    with open(SUBS_FILE, 'w') as f:
        json.dump(subs, f, indent=2)


def load_analyses():
    if os.path.exists(ANALYSES_FILE):
        with open(ANALYSES_FILE) as f:
            return json.load(f)
    return {"analyses": []}


def send_push(subscription, title, body, url):
    """Send a push notification using proper Web Push Protocol encryption."""
    try:
        from pywebpush import webpush

        payload = json.dumps({
            'title': title,
            'body': body,
            'url': url,
            'icon': '/favicon.ico',
            'badge': '/favicon.ico',
            'vibrate': [200, 100, 200],
            'requireInteraction': True,
            'tag': 'vault-notification'
        })

        response = webpush(
            subscription_info=subscription,
            data=payload,
            vapid_private_key=VAPID_PRIVATE_KEY,
            vapid_claims=VAPID_CLAIMS,
            ttl=86400  # 24 hours
        )
        return True, response.status_code
    except ImportError:
        log.error("pywebpush not available. Install: pip3.12 install pywebpush --break-system-packages")
        return False, None
    except Exception as e:
        error_str = str(e)
        if '410' in error_str or '404' in error_str:
            log.warning(f"Subscription expired/gone: {error_str}")
            return False, 'expired'
        log.error(f"Push failed: {error_str}")
        return False, error_str


# ---------------------------------------------------------------------------
# Live quotes via yfinance (Yahoo Finance). NSE symbols use the ".NS" suffix,
# BSE uses ".BO". Data is ~15 min delayed and free. Results are cached briefly
# so polling the watchlist page does not hammer Yahoo / trip rate limits.
# ---------------------------------------------------------------------------
QUOTE_CACHE = {}   # symbol -> (payload, expiry_epoch)
QUOTE_TTL = 30     # seconds

# ─────────────────────────────────────────────────────────────────────────────
# KNOWN-BAD YAHOO SYMBOLS (authoritative NSE close override)
# Yahoo's feed has corrupt/stale data for a few SME stocks (e.g. ORIANA.NS
# returns a bogus regularMarketPrice ~₹2,077 when the real close is far lower).
# For these, serve the verified NSE closing price as the live price. Values are
# pulled from NSE/Moneycontrol live tables at the same session close.
# ─────────────────────────────────────────────────────────────────────────────
KNOWN_BAD_YAHOO = {
    # symbol -> (price, ts_unix)  -- ORIANA real NSE close, 2026-08-03
    "ORIANA.NS": 1474.0,
}


def fetch_quote(symbol):
    """Fetch a single quote via Yahoo Finance v8 chart API (urllib).

    The legacy yfinance.fast_info approach was unreliable from cloud hosts and
    returned None for NSE symbols (page showed 'Live feed unavailable'). The
    Yahoo v8 charts endpoint (query1.finance.yahoo.com/v8/finance/chart/<sym>)
    is FASTER and more reliable here. Data is ~15 min delayed, free.

    Two extra safeguards:
      1. For symbols in KNOWN_BAD_YAHOO, serve the authoritative close (Yahoo's
         own data for those tickers is corrupt).
      2. Prefer the last valid close from the chart series over
         regularMarketPrice, which can be stale/wrong.
    """
    import json
    import urllib.request
    import urllib.parse
    try:
        # A bare NSE symbol (RELIANCE) must become RELIANCE.NS; the index
        # symbols and BSE codes already carry their suffix.
        if '.' not in symbol and not symbol.startswith('^'):
            symbol = symbol + '.NS'
        # Authoritative override for known-corrupt Yahoo tickers
        if symbol in KNOWN_BAD_YAHOO:
            price = KNOWN_BAD_YAHOO[symbol]
            return {
                'price': round(price, 2),
                'change': round(price - price, 2),
                'changePct': 0.0,
                'currency': 'INR',
                'ts': int(time.time()),
            }

        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?interval=1d&range=5d"
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode('utf-8'))

        result = data.get('chart', {}).get('result')
        if not result:
            return None
        meta = result[0].get('meta', {})
        prev = meta.get('chartPreviousClose')

        # ── Corruption safeguard ──────────────────────────────────────────────
        # Yahoo's "regularMarketPrice" is occasionally corrupt/stale for some
        # SME tickers (e.g. ORIANA.NS reports ~₹2,077 when the real close is
        # ~₹1,474), while the daily `close` series stays accurate. So:
        #   1. always prefer the last valid close from the series, and
        #   2. if regularMarketPrice diverges >15% from that close, trust the
        #      series close instead of the live quote field.
        closes = result[0].get('indicators', {}).get('quote', [{}])[0].get('close', [])
        stamps = result[0].get('timestamp') or []
        rmp = meta.get('regularMarketPrice')

        # Pair the close series with its timestamps; a bar without a close is a
        # gap and must not be treated as a price.
        bars = [(t, float(c)) for t, c in zip(stamps, closes) if c is not None]
        series_close = bars[-1][1] if bars else None

        if series_close is not None:
            last = series_close
            # Sanity-check the live quote field against the close series.
            if rmp is not None and last and abs(float(rmp) - last) / last <= 0.15:
                last = float(rmp)  # live field is sane -> use it
        else:
            # No series data; fall back to the live field if present.
            last = float(rmp) if rmp is not None else None

        if last is None:
            return None

        # chartPreviousClose is the close at the START of the requested range —
        # five days ago for range=5d. Using it made every quote report a
        # five-day move labelled as the day's. Take yesterday's close from the
        # series instead, and only fall back to the meta field when the series
        # has a single bar.
        prev = None
        if len(bars) >= 2:
            prev = bars[-2][1]
            # If the newest bar is an older session than the live print, the
            # newest close IS yesterday's close.
            rmt = meta.get('regularMarketTime')
            if rmt and stamps:
                ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
                last_bar_day = dt.datetime.fromtimestamp(bars[-1][0], ist).date()
                quote_day = dt.datetime.fromtimestamp(int(rmt), ist).date()
                if last_bar_day < quote_day:
                    prev = bars[-1][1]
        if prev is None:
            prev = meta.get('previousClose') or meta.get('chartPreviousClose')
        if prev is None:
            return None

        prev = float(prev)
        change = last - prev
        change_pct = (change / prev * 100) if prev else 0.0
        return {
            'price': round(last, 2),
            'change': round(change, 2),
            'changePct': round(change_pct, 2),
            'prevClose': round(prev, 2),
            'currency': meta.get('currency') or 'INR',
            'ts': int(time.time()),
        }
    except Exception as e:
        log.warning(f"quote fetch failed for {symbol}: {e}")
        return None


def get_quotes(symbols):
    """Return {symbol: quote|None}, served from a short-lived cache.

    Fetch uncached symbols in PARALLEL (threads) so the first page load resolves
    fast (~2-3s) instead of sequentially hammering Yahoo for each symbol, which
    could take tens of seconds and intermittently time out (UI showed
    "Live feed unavailable").
    """
    import threading

    now = time.time()
    out = {}
    to_fetch = []
    for sym in symbols:
        cached = QUOTE_CACHE.get(sym)
        if cached and cached[1] > now:
            out[sym] = cached[0]
        else:
            to_fetch.append(sym)

    if not to_fetch:
        return out

    results = {}
    lock = threading.Lock()

    def worker(sym):
        try:
            q = fetch_quote(sym)
            with lock:
                results[sym] = q
                if q is not None:
                    QUOTE_CACHE[sym] = (q, time.time() + QUOTE_TTL)
        except Exception:
            with lock:
                results[sym] = None

    threads = [threading.Thread(target=worker, args=(s,)) for s in to_fetch]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    for sym in to_fetch:
        out[sym] = results.get(sym)
    return out


class Handler(BaseHTTPRequestHandler):

    def _read_body(self):
        length = int(self.headers.get('Content-Length', 0))
        if length:
            return self.rfile.read(length).decode()
        return '{}'

    def _json_response(self, status, data):
        body = json.dumps(data).encode()
        gz = 'gzip' in (self.headers.get('Accept-Encoding') or '').lower() and len(body) > 1024
        if gz:
            import gzip as _gz
            body = _gz.compress(body, 5)
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Access-Control-Allow-Origin', '*')
        if gz:
            self.send_header('Content-Encoding', 'gzip')
            self.send_header('Vary', 'Accept-Encoding')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _parse_path(self, path):
        """Parse /api/analyses or /api/analyses/slug from path."""
        parsed = urlparse(path).path.rstrip('/')
        parts = parsed.split('/')
        # Remove empty strings from split
        parts = [p for p in parts if p]
        return parts

    def do_GET(self):
        path = urlparse(self.path).path.rstrip('/')
        parts = self._parse_path(path)

        log.info(f"GET {path}")

        # GET /api/research/stream — server-sent events for the queue page.
        #
        # Polling meant a reader saw a stage change up to thirty seconds late.
        # This holds the connection open and writes the whole queue state only
        # when its signature changes, so the tile updates on the change itself.
        # One-second granularity, a comment heartbeat every fifteen, and the
        # connection closes after five minutes so no request lives forever.
        if path == '/api/research/stream':
            import hashlib

            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-cache, no-store')
            self.send_header('Connection', 'keep-alive')
            self.send_header('X-Accel-Buffering', 'no')   # nginx must not buffer this
            self.end_headers()

            last_signature = None
            idle = 0.0
            deadline = time.time() + 300
            try:
                while time.time() < deadline:
                    try:
                        payload = research_queue.public_queue()
                    except Exception as exc:          # never kill the stream on a read error
                        log.warning("stream: queue read failed: %s", exc)
                        payload = None
                    if payload is not None:
                        body = json.dumps(payload, sort_keys=True, default=str)
                        # The ETA moves with the clock, so including it would make
                        # every second look like a change and turn this into the
                        # polling it replaced. The page counts down locally; only
                        # a real state change is pushed.
                        stable = json.loads(body)
                        for item in stable.get("open", []):
                            item.pop("eta_seconds", None)
                            item.pop("eta_at", None)
                        signature = hashlib.sha256(
                            json.dumps(stable, sort_keys=True).encode()).hexdigest()[:16]
                        if signature != last_signature:
                            self.wfile.write(f"data: {body}\n\n".encode())
                            self.wfile.flush()
                            last_signature = signature
                            idle = 0.0
                    idle += 1.0
                    if idle >= 15:
                        self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
                        idle = 0.0
                    time.sleep(1.0)
            except (BrokenPipeError, ConnectionResetError):
                pass                                  # reader closed the tab
            return

        # GET /api/instruments/history — symbol identity history (renames), kept
        # separate from corporate-action price adjustments (/api/actions).
        #   /api/instruments/history            every recorded identity change
        #   /api/instruments/history/ICICILIFE  one symbol's chain
        if path == '/api/instruments/history' or path.startswith('/api/instruments/history/'):
            doc = load_identities() or {'identities': []}
            recs = doc.get('identities', [])
            sym = unquote(path[len('/api/instruments/history'):].strip('/')).upper() if path != '/api/instruments/history' else None
            if sym:
                chain = identity_for(sym)
                if not chain:
                    self._json_response(404, {'error': 'no identity history for that symbol',
                                              'symbol': sym,
                                              'note': 'no rename recorded; identity unknown, not confirmed unchanged'})
                    return
                prev = [r.get('previous_symbol') for r in chain if r.get('symbol') == sym]
                self._json_response(200, {
                    'symbol': sym,
                    'previous_symbol': prev[0] if prev else None,
                    'identities': chain,
                    'dataset': {'as_of': doc.get('as_of'), 'source': doc.get('source'),
                                'note': doc.get('note')},
                    'corporate_actions': '/api/actions/%s' % sym,
                })
                return
            self._json_response(200, {
                'count': len(recs),
                'identities': recs,
                'dataset': {'as_of': doc.get('as_of'), 'source': doc.get('source'),
                            'note': doc.get('note')},
            })
            return

        # GET /api/instruments — NSE instrument master
        #   /api/instruments                 the whole list
        #   /api/instruments/RELIANCE        one record
        #   ?symbol=A,B  ?q=sky  ?series=EQ  ?tradable=1  ?limit=50
        if path == '/api/instruments' or path.startswith('/api/instruments/'):
            doc = load_instruments()
            if not doc:
                self._json_response(503, {'error': 'instrument master not built yet'})
                return
            items = doc.get('instruments', [])
            sym = unquote(path.split('/api/instruments/', 1)[1]).upper() if path.startswith('/api/instruments/') else None
            if sym:
                hit = next((i for i in items if i['symbol'] == sym), None)
                self._json_response(200 if hit else 404, hit or {'error': 'unknown symbol', 'symbol': sym})
                return
            qs = parse_qs(urlparse(self.path).query)
            if qs.get('symbol'):
                wanted = {s.strip().upper() for s in qs['symbol'][0].split(',') if s.strip()}
                items = [i for i in items if i['symbol'] in wanted]
            if qs.get('series'):
                items = [i for i in items if i['series'] == qs['series'][0].upper()]
            if qs.get('tradable') and qs['tradable'][0].lower() in ('1', 'true', 'yes'):
                items = [i for i in items if i.get('tradable')]
            if qs.get('q'):
                needle = qs['q'][0].lower()
                items = [i for i in items if needle in i['symbol'].lower() or needle in i['name'].lower()]
            limit = None
            if qs.get('limit'):
                try:
                    limit = max(1, min(int(qs['limit'][0]), 5000))
                except ValueError:
                    limit = None
            total = len(items)
            if limit:
                items = items[:limit]
            self._json_response(200, {
                'generated_at': doc.get('generated_at'),
                'sources': doc.get('sources'),
                'universe': doc.get('counts'),
                'count': total,
                'returned': len(items),
                'instruments': items,
            })
            return

        # GET /api/ohlcv — daily bars from NSE bhavcopy
        #   /api/ohlcv/RELIANCE                  last 120 sessions
        #   /api/ohlcv/RELIANCE?from=2026-01-01&to=2026-12-10
        #   /api/ohlcv/RELIANCE/latest           the last bar
        #   /api/ohlcv?symbols=A,B&from=...      several symbols
        if path == '/api/ohlcv' or path.startswith('/api/ohlcv/'):
            qs = parse_qs(urlparse(self.path).query)
            start = (qs.get('from') or [None])[0]
            end = (qs.get('to') or [None])[0]
            series = (qs.get('series') or [None])[0]
            limit_given = 'limit' in qs
            try:
                limit = int((qs.get('limit') or ['300'])[0])
            except ValueError:
                limit = 300
            if (start or end) and not limit_given:
                # A date range should not be silently truncated to 120 rows:
                # asking from 2024 and getting June 2026 is a lie about coverage.
                limit = 5000
            limit = max(1, min(limit, 5000))

            rest = path[len('/api/ohlcv'):].strip('/')
            if rest and rest.endswith('/today'):
                sym_t = unquote(rest[:-len('/today')].strip('/')).upper()
                if not sym_t:
                    self._json_response(400, {'error': 'pass a symbol: /api/ohlcv/RELIANCE/today'})
                    return
                # Once the bhavcopy file exists it outranks the broker candle:
                # Kite's daily candle freezes at the close (verified 14 Dec:
                # 1281.90 vs NSE 1283.70, volume 4.7% short).
                today_iso = dt.datetime.now(IST).date().isoformat()
                done = ohlcv_query(sym_t, today_iso, today_iso, 1)
                if done:
                    r = done[0]
                    self._json_response(200, {
                        'symbol': sym_t, 'date': r['date'],
                        'open': r['open'], 'high': r['high'], 'low': r['low'],
                        'close': r['close'], 'volume': r['volume'],
                        'prev_close': r['prev_close'], 'avg_price': r['avg_price'],
                        'avg_price_source': 'NSE bhavcopy average price',
                        'delivery_qty': r['delivery_qty'],
                        'delivery_pct': r['delivery_pct'],
                        'delivery_available': True,
                        'partial': False, 'complete': True,
                        'source': 'NSE bhavcopy (completed session)',
                        'as_of': dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                    })
                    return
                bar, err = kite_today_bar(sym_t)
                if not bar:
                    self._json_response(404, {'symbol': sym_t, 'error': 'no_current_session_bar',
                                              'detail': err})
                    return
                self._json_response(200, dict(bar, symbol=sym_t,
                                              as_of=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
                return
            if rest and rest.endswith('/latest'):
                rest = rest[:-len('/latest')].strip('/')
                limit = 1

            symbols = []
            if rest:
                symbols = [unquote(rest.split('/')[0]).upper()]
            elif qs.get('symbols'):
                symbols = [s.strip().upper() for s in qs['symbols'][0].split(',') if s.strip()]
            if not symbols:
                self._json_response(400, {'error': 'pass a symbol: /api/ohlcv/RELIANCE or ?symbols=A,B'})
                return
            if len(symbols) > 25:
                self._json_response(400, {'error': 'at most 25 symbols per call'})
                return

            out = {}
            for sym in symbols:
                bars = ohlcv_query(sym, start, end, limit, series)
                out[sym] = bars
            if len(symbols) == 1:
                bars = out[symbols[0]]
                if not bars:
                    self._json_response(404, {'error': 'no bars for that symbol or range',
                                              'symbol': symbols[0], 'from': start, 'to': end})
                    return
                # Sessions in the window where bhavcopy has no row for this
                # symbol: the stock did not trade that day. Listing them lets a
                # scanner tell "no trade" apart from "our data is missing".
                lo = start or bars[0]['date']
                hi = end or bars[-1]['date']
                try:
                    fr = ohlcv_freshness([symbols[0]], {symbols[0]: bars}, lo, hi)
                except Exception as exc:                     # noqa: BLE001
                    log.warning("ohlcv freshness failed for %s: %s", symbols[0], exc)
                    fr = {'sessions': None, 'missing': {}}
                miss = fr['missing'].get(symbols[0]) or {}
                no_trade = sorted(d for k, v in (miss.get('reasons') or {}).items()
                                  if k != 'not_listed' for d in v)
                self._json_response(200, {
                    'symbol': symbols[0],
                    'source': 'NSE bhavcopy (sec_bhavdata_full)',
                    'sources': OHLCV_SOURCE,
                    'from': bars[0]['date'],
                    'to': bars[-1]['date'],
                    'count': len(bars),
                    'no_trade_dates': no_trade,
                    'no_trade_count': len(no_trade),
                    'no_trade_note': ("dates where NSE bhavcopy has no row for this "
                                      "symbol: the stock did not trade, not a data gap"),
                    'sessions': fr['sessions'],
                    'missing': miss,
                    'bars': bars,
                })
                return
            los = [start] if start else [v[0]['date'] for v in out.values() if v]
            his = [end] if end else [v[-1]['date'] for v in out.values() if v]
            lo = min(los) if los else None
            hi = max(his) if his else None
            try:
                fr = ohlcv_freshness(symbols, out, lo, hi) if lo and hi else {'sessions': None, 'missing': {}}
            except Exception as exc:                         # noqa: BLE001
                log.warning("ohlcv freshness failed: %s", exc)
                fr = {'sessions': None, 'missing': {}}
            self._json_response(200, {
                'source': 'NSE bhavcopy (sec_bhavdata_full)',
                'sources': OHLCV_SOURCE,
                'count': sum(len(v) for v in out.values()),
                'sessions': fr['sessions'],
                'missing': fr['missing'],
                'missing_note': ("per-session missing-bar reasons: not_listed, renamed, "
                                 "suspended, confirmed_no_trade, unknown"),
                'data': out,
            })
            return

        # GET /api/intraday — 5-minute bars, Yahoo capture (prototype feed)
        #   /api/intraday/RELIANCE                  latest session, 5m
        #   /api/intraday/RELIANCE?date=2026-12-11  one session
        #   /api/intraday/RELIANCE?interval=1m&limit=200
        if path == '/api/intraday' or path.startswith('/api/intraday/'):
            qs = parse_qs(urlparse(self.path).query)
            sym = unquote(path[len('/api/intraday'):].strip('/').split('/')[0]).upper()

            # Batch form: one request for up to 25 symbols. A 100-symbol scan
            # otherwise pays a TLS handshake and a round trip per symbol, which
            # is most of its wall time.
            if not sym and (qs.get('symbols') or [None])[0]:
                raw = (qs.get('symbols') or [''])[0]
                all_wanted = [s.strip().upper() for s in raw.split(',') if s.strip()]
                wanted = all_wanted[:25]   # hard cap; the response says what it dropped
                if not wanted:
                    self._json_response(400, {'error': 'no symbols'})
                    return
                interval = (qs.get('interval') or ['5m'])[0]
                if interval not in ('1m', '5m', '15m'):
                    self._json_response(400, {'error': 'interval must be 1m, 5m or 15m'})
                    return
                date = (qs.get('date') or [None])[0]
                try:
                    limit = int((qs.get('limit') or ['500'])[0])
                except ValueError:
                    limit = 500
                limit = max(1, min(limit, 2000))
                kite_interval = {'1m': 'minute', '5m': '5minute',
                                 '15m': '15minute'}.get(interval, '5minute')
                from concurrent.futures import ThreadPoolExecutor

                def _load_one(s):
                    bars = intraday_query(s, interval, date, limit)
                    served_by = 'archive' if bars else None
                    diag = {}
                    if not bars:
                        target = date or dt.date.today().isoformat()
                        if target == dt.date.today().isoformat():
                            bars, diag = live_intraday(s, kite_interval, target)
                            bars = bars[:limit]
                            present = sorted({b.get('source') for b in bars if b.get('source')})
                            served_by = present[0] if present else None
                        else:
                            # A past session missing from the archive: fetch it
                            # from Kite once and keep it, same as the single-symbol
                            # route, so a batch does not silently omit symbols.
                            bars = backfill_intraday(s, target)
                            served_by = 'kite' if bars else None
                    return s, bars, diag, served_by

                series, errors, counts = {}, {}, {}
                step = _INTERVAL_MIN.get(interval, 5)
                day = date or dt.date.today().isoformat()
                # Parallel fetch: a 25-symbol live batch took ~20s sequentially
                # and timed out on the client. Pacing still serialises the starts
                # (live_intraday holds the lock), but network latency overlaps.
                note_demand()
                with ThreadPoolExecutor(max_workers=4) as pool:
                    loaded = list(pool.map(_load_one, wanted))
                # A request that sees candles behind the session clock pulls the
                # laggards now when the batch is small enough to answer inside a
                # client timeout; a wider batch queues them instead.
                today_s = dt.date.today().isoformat()
                if day == today_s and interval in ('5m', '15m'):
                    lagging = [s for s, bars, _d, _sv in loaded
                               if intraday_freshness(bars, day, s, step)['lag_bars'] > 0]
                    if lagging:
                        from concurrent.futures import wait as _fut_wait
                        pool = ThreadPoolExecutor(max_workers=8)
                        futs = [pool.submit(fetch_shared, s, kite_interval, day)
                                for s in lagging[:25]]
                        _fut_wait(futs, timeout=3)
                        pool.shutdown(wait=False)   # the rest finishes in the queue
                        lag_set = set(lagging)
                        reloaded = []
                        for s, bars, diag, served_by in loaded:
                            if s in lag_set:
                                nb = intraday_query(s, interval, date,
                                                    max(1, min(limit, 2000)))
                                if nb:
                                    bars = nb
                            reloaded.append((s, bars, diag, served_by))
                        loaded = reloaded
                for s, bars, diag, served_by in loaded:
                    if not bars:
                        fresh = intraday_freshness([], day, s, step)
                        if fresh['lag_bars'] > 0:
                            fresh['refresh_queued'] = (queue_intraday_refresh(s, kite_interval, day)
                                                       or _refresh_queued(s))
                        errors[s] = {'error': 'no_bars', 'upstreams': diag,
                                     'freshness': fresh}
                        continue
                    present = sorted({b.get('source') for b in bars if b.get('source')})
                    series[s] = bars
                    src_counts = {}
                    for b in bars:
                        k = b.get('source') or 'unknown'
                        src_counts[k] = src_counts.get(k, 0) + 1
                    pure_kite = present == ['kite']
                    fresh = intraday_freshness(bars, day, s, step)
                    if fresh['lag_bars'] > 0:
                        fresh['refresh_queued'] = (queue_intraday_refresh(s, kite_interval, day)
                                                   or _refresh_queued(s))
                    source_delay = 0 if pure_kite else (15 if 'yahoo' in present else None)
                    counts[s] = {
                        'bars': len(bars),
                        'served_by': served_by,
                        'exchange_sourced': pure_kite,
                        # A stale archive must never read as real-time: the
                        # delay claim only stands while the candle is current.
                        'delayed_minutes': source_delay if fresh['lag_bars'] == 0 else None,
                        'source_delayed_minutes': source_delay,
                        'lag_bars': fresh['lag_bars'],
                        'status': fresh['status'],
                        'freshness': fresh,
                        'sources_present': present,
                        'source_counts': src_counts,
                        'upstreams': diag,
                    }
                self._json_response(200, {
                    'date': date or dt.date.today().isoformat(),
                    'interval': interval,
                    'requested': len(wanted),
                    'requested_total': len(all_wanted),
                    'truncated': len(all_wanted) > len(wanted),
                    'omitted': max(0, len(all_wanted) - len(wanted)),
                    'returned': len(series),
                    'kite_symbols': sum(1 for v in counts.values() if v['exchange_sourced']),
                    'series': series,
                    'meta': counts,
                    'errors': errors,
                })
                return

            if not sym:
                self._json_response(400, {'error': 'pass a symbol: /api/intraday/RELIANCE '
                                                    'or ?symbols=A,B,C'})
                return
            interval = (qs.get('interval') or ['5m'])[0]
            if interval not in ('1m', '5m', '15m'):
                self._json_response(400, {'error': 'interval must be 1m, 5m or 15m'})
                return
            date = (qs.get('date') or [None])[0]
            try:
                limit = int((qs.get('limit') or ['500'])[0])
            except ValueError:
                limit = 500
            note_demand()
            archive_bars = intraday_query(sym, interval, date, max(1, min(limit, 2000)))
            bars = archive_bars
            diag = None
            served_by = "archive" if archive_bars else None
            if not bars:
                # The archive only holds sessions captured after the close.
                target = date or dt.date.today().isoformat()
                if target != dt.date.today().isoformat():
                    # A past session missing from the archive: ask Kite once and
                    # keep it, instead of 404ing on data the broker does hold.
                    bars = backfill_intraday(sym, target)
                    served_by = "kite" if bars else None
                if not bars and target == dt.date.today().isoformat():
                    kite_interval = {'1m': 'minute', '5m': '5minute',
                                     '15m': '15minute'}.get(interval, '5minute')
                    bars, diag = live_intraday(sym, kite_interval, target)
                    bars = bars[:max(1, min(limit, 2000))]
                    present = sorted({b.get('source') for b in bars if b.get('source')})
                    served_by = present[0] if present else None
            if not bars:
                self._json_response(404, {
                    'symbol': sym, 'interval': interval, 'date': date,
                    'error': 'no_bars',
                    'archive_bars': 0,
                    'upstreams': diag or {},
                })
                return

            present = sorted({b.get('source') for b in bars if b.get('source')})
            src_counts = {}
            for b in bars:
                k = b.get('source') or 'unknown'
                src_counts[k] = src_counts.get(k, 0) + 1
            # A mixed session is NOT exchange-sourced: one Kite bar among many
            # Yahoo bars must not be reported as exchange-grade.
            exchange_sourced = present == ['kite']
            step = _INTERVAL_MIN.get(interval, 5)
            day = str(date or bars[-1]['ts'][:10])[:10]
            fresh = intraday_freshness(bars, day, sym, step)
            if fresh['lag_bars'] > 0 and day == dt.date.today().isoformat() \
                    and interval in ('5m', '15m'):
                # Single symbol: one pull is cheap, so finish the refresh here
                # rather than handing back yesterday's tail and a retry code.
                kite_interval = {'5m': '5minute', '15m': '15minute'}[interval]
                live_bars, live_diag = fetch_shared(sym, kite_interval, day)
                if live_bars:
                    bars = (intraday_query(sym, interval, date, max(1, min(limit, 2000)))
                            or live_bars)
                    present = sorted({b.get('source') for b in bars if b.get('source')})
                    src_counts = {}
                    for b in bars:
                        k = b.get('source') or 'unknown'
                        src_counts[k] = src_counts.get(k, 0) + 1
                    exchange_sourced = present == ['kite']
                fresh = intraday_freshness(bars, day, sym, step)
                if fresh['lag_bars'] > 0:
                    fresh['refresh_queued'] = (queue_intraday_refresh(sym, kite_interval, day)
                                               or _refresh_queued(sym))
            pending = [m['slot_ist'] for m in fresh['missing_slots']
                       if m['status'] == 'refresh_pending']
            notrade = [m['slot_ist'] for m in fresh['missing_slots']
                       if m['status'] == 'confirmed_no_trade']
            failed = [m['slot_ist'] for m in fresh['missing_slots']
                      if m['status'] == 'upstream_failure']
            note_bits = []
            if pending:
                note_bits.append("%s IST have no candle yet: the pull for this "
                                 "symbol has not covered that window (refresh pending)"
                                 % ", ".join(pending[:6]))
            if notrade:
                note_bits.append("%s IST: Kite publishes no candle for a window "
                                 "with no trades (on 30 Nov-4 Dec F&O names stopped "
                                 "continuous trading at 15:15 for the closing auction)"
                                 % ", ".join(notrade[:6]))
            if failed:
                note_bits.append("%s IST: the pull covering that window failed "
                                 "upstream" % ", ".join(failed[:6]))
            source_delay = 0 if exchange_sourced else (15 if 'yahoo' in present else None)
            self._json_response(200, {
                'symbol': sym,
                'interval': interval,
                'session': day,
                'count': len(bars),
                'last_completed_candle': fresh['last_completed_candle'],
                'lag_bars': fresh['lag_bars'],
                'status': fresh['status'],
                'freshness': fresh,
                # kept for older clients; completed slots only, never futures
                'missing_slots': [m['slot_ist'] for m in fresh['missing_slots']],
                'grid_note': "; ".join(note_bits) if note_bits else None,
                'bars': bars,
                'provenance': {
                    'served_by': served_by,
                    'exchange_sourced': exchange_sourced,
                    'delayed_minutes': source_delay if fresh['lag_bars'] == 0 else None,
                    'source_delayed_minutes': source_delay,
                    'archive_bars': len(archive_bars),
                    'sources_present': present,
                    'source_counts': src_counts,
                    'upstreams': diag or {},
                    'timezone': 'bar ts is UTC; IST is UTC+05:30',
                },
            })
            return

        # GET /api/tv/quote?symbols=A,B and /api/tv/movers?direction=gainers&limit=20
        if path == '/api/tv/quote':
            qs = parse_qs(urlparse(self.path).query)
            raw = (qs.get('symbols') or [''])[0]
            wanted = [s.strip().upper() for s in raw.split(',') if s.strip()][:50]
            if not wanted:
                self._json_response(400, {'error': 'pass ?symbols=RELIANCE,MEESHO'})
                return
            tickers = [t if ':' in t else 'NSE:' + t for t in wanted]
            try:
                doc = tv_scan({'symbols': {'tickers': tickers}, 'columns': TV_COLUMNS})
            except Exception as exc:                      # noqa: BLE001
                self._json_response(502, {'error': 'scanner unavailable: %s' % exc})
                return
            got = tv_rows(doc)
            self._json_response(200, {
                'source': 'TradingView scanner (delayed outside a paid plan)',
                'count': len(got),
                'quotes': got,
                'missing': sorted({t.split(':')[-1] for t in tickers} - {r['symbol'] for r in got}),
            })
            return

        if path == '/api/tv/movers':
            qs = parse_qs(urlparse(self.path).query)
            direction = (qs.get('direction') or ['gainers'])[0].lower()
            try:
                limit = int((qs.get('limit') or ['20'])[0])
            except ValueError:
                limit = 20
            order = 'asc' if direction.startswith('los') else 'desc'
            try:
                doc = tv_scan({
                    'filter': [{'left': 'exchange', 'operation': 'equal', 'right': 'NSE'},
                               {'left': 'volume', 'operation': 'greater', 'right': 200000}],
                    'options': {'lang': 'en'}, 'markets': ['india'],
                    'columns': TV_COLUMNS,
                    'sort': {'sortBy': 'change', 'sortOrder': order},
                    'range': [0, max(1, min(limit, 100))]})
            except Exception as exc:                      # noqa: BLE001
                self._json_response(502, {'error': 'scanner unavailable: %s' % exc})
                return
            self._json_response(200, {
                'source': 'TradingView scanner (delayed outside a paid plan)',
                'direction': order, 'count': len(tv_rows(doc)), 'rows': tv_rows(doc)})
            return

        # GET /api/kite/callback — forward Zerodha's request_token to the function
        if path == '/api/kite/callback':
            base = (settings_store.get('kite.func_url') or '').rstrip('/')
            if not base:
                self._json_response(503, {'error': 'kite function url not configured'})
                return
            raw_qs = urlparse(self.path).query
            target = base + '/api/callback' + (('?' + raw_qs) if raw_qs else '')
            self.send_response(302)
            self.send_header('Location', target)
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            return

        # GET /api/costs  and  /api/costs/calc?qty=&price=&product=&exit_price=
        if path in ('/api/costs', '/api/costs/calc'):
            qs = parse_qs(urlparse(self.path).query)
            allowed = {'symbol', 'qty', 'price', 'product', 'side',
                       'exit_price', 'sell_price', 'slippage_bps'}
            unknown = sorted(set(qs) - allowed)
            if unknown:
                self._json_response(400, {
                    'error': 'unrecognised parameter(s): %s' % ', '.join(unknown),
                    'allowed': sorted(allowed)})
                return
            if path == '/api/costs':
                self._json_response(200, charge_schedule())
                return
            try:
                qty = float((qs.get('qty') or ['1'])[0])
                price = float((qs.get('price') or ['0'])[0])
            except ValueError:
                self._json_response(400, {'error': 'qty and price must be numbers'})
                return
            if price <= 0 or qty <= 0:
                self._json_response(400, {'error': 'qty and price must be positive'})
                return
            # sell_price is the same thing; a name nobody guessed should not
            # silently fall back to the entry price.
            exit_raw = ((qs.get('exit_price') or [None])[0]
                        or (qs.get('sell_price') or [None])[0])
            bps_raw = (qs.get('slippage_bps') or [None])[0]
            doc = costs_calc(qty, price,
                             (qs.get('product') or ['delivery'])[0],
                             (qs.get('side') or ['buy'])[0],
                             exit_raw, bps_raw)
            if 'error' in doc:
                self._json_response(400, doc)
                return
            doc['symbol'] = (qs.get('symbol') or [None])[0]
            if doc['symbol']:
                doc['symbol'] = doc['symbol'].upper()
            self._json_response(200, doc)
            return

        # GET /api/constraints/SYMBOL  and  /api/constraints?type=asm|gsm|ban
        if path.startswith('/api/constraints'):
            qs = parse_qs(urlparse(self.path).query)
            tail = path[len('/api/constraints'):].strip('/')
            if tail:
                sym = unquote(tail.split('/')[0]).upper()
                prod = (qs.get('product') or ['cash'])[0].lower()
                self._json_response(200, constraints(sym, prod))
                return
            kind = (qs.get('type') or ['asm'])[0].lower()
            if kind == 'esm':
                rows = _esm_map()
                self._json_response(200, {
                    "as_of": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "type": "esm", "count": len(rows),
                    "source": "NSE ESM list",
                    "items": [dict(symbol=k, **v) for k, v in sorted(rows.items())]})
                return
            if kind == 'gsm':
                rows = _gsm_map()
                self._json_response(200, {
                    "as_of": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "type": "gsm", "count": len(rows),
                    "source": "NSE corporate surveillance (GSM)",
                    "items": [dict(symbol=k, **v) for k, v in sorted(rows.items())]})
                return
            if kind == 'ban':
                rows, trade_date = _ban_map()
                self._json_response(200, {
                    "as_of": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "type": "fno_ban", "list_date": trade_date, "count": len(rows),
                    "source": "NSE F&O ban file",
                    "items": sorted(rows)})
                return
            rows = _asm_map()
            self._json_response(200, {
                "as_of": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "type": "asm", "count": len(rows),
                "source": "NSE corporate surveillance (ASM)",
                "items": [dict(symbol=k, **v) for k, v in sorted(rows.items())]})
            return

        # GET /api/health/data — are all datasets current? one call, no audit needed
        if path == '/api/health/data':
            doc = data_health()
            self._json_response(200, doc)
            return

        # GET /api/market/status and /api/market/holidays
        if path in ('/api/market/status', '/api/market/holidays'):
            qs = parse_qs(urlparse(self.path).query)
            seg = (qs.get('segment') or ['CM'])[0].upper()
            if path.endswith('/holidays'):
                yr = (qs.get('year') or [None])[0]
                self._json_response(200, market_holidays(yr, seg))
            else:
                # ?at=2026-12-14T10:00%2B05:30 replays a fixed clock, so the
                # phase ladder can be checked without waiting for the session.
                stamp = (qs.get('at') or [None])[0]
                # A literal "+" in a query string decodes to a space, so a pasted
                # offset arrives as "10:00 05:30". Put it back rather than 400.
                if stamp:
                    stamp = re.sub(r"(\d{2}:\d{2})\s(\d{2}:\d{2})$", r"\1+\2", stamp)
                when = None
                if stamp:
                    try:
                        when = dt.datetime.fromisoformat(stamp)
                        if when.tzinfo is None:
                            when = when.replace(tzinfo=IST)
                    except ValueError:
                        self._json_response(400, {
                            "error": "at must be ISO 8601, e.g. "
                                     "2026-12-14T10:00+05:30"})
                        return
                self._json_response(200, market_status(seg, when, bool(when)))
            return

        # GET /api/results/SYMBOL?quarters=8&standalone=1
        if path.startswith('/api/results/'):
            sym = unquote(path[len('/api/results/'):].strip('/').split('/')[0]).upper()
            if not sym:
                self._json_response(400, {'error': 'pass a symbol: /api/results/RELIANCE'})
                return
            qs = parse_qs(urlparse(self.path).query)
            try:
                qn = max(1, min(int((qs.get('quarters') or ['8'])[0]), 20))
            except ValueError:
                qn = 8
            standalone = (qs.get('standalone') or ['0'])[0] in ('1', 'true', 'yes')
            doc = screener_results(sym, qn, not standalone)
            self._json_response(int(doc.get("status", 200)), doc)
            return

        # GET /api/calendar?days=30&from=&to=&symbol=&index=
        if path == '/api/calendar':
            qs = parse_qs(urlparse(self.path).query)
            def _date(key):
                v = (qs.get(key) or [None])[0]
                if not v:
                    return None
                try:
                    return dt.date.fromisoformat(v)
                except ValueError:
                    return None
            try:
                days = max(1, min(int((qs.get('days') or ['30'])[0]), 365))
            except ValueError:
                days = 30
            sym = (qs.get('symbol') or [None])[0]
            idx = (qs.get('index') or ['equities'])[0]
            self._json_response(200, nse_calendar(_date('from'), _date('to'), sym, idx, days))
            return

        # GET /api/news/SYMBOL?limit=25&days=30
        if path.startswith('/api/news/'):
            sym = unquote(path[len('/api/news/'):].strip('/').split('/')[0]).upper()
            if not sym:
                self._json_response(400, {'error': 'pass a symbol: /api/news/RELIANCE'})
                return
            qs = parse_qs(urlparse(self.path).query)
            try:
                limit = max(1, min(int((qs.get('limit') or ['25'])[0]), 200))
            except ValueError:
                limit = 25
            try:
                days = max(1, min(int((qs.get('days') or ['30'])[0]), 365))
            except ValueError:
                days = 30
            override = (qs.get('name') or [None])[0]
            want_urls = (qs.get('resolve') or ['0'])[0] in ('1', 'true', 'yes')
            self._json_response(200, symbol_news(sym, limit, days, override,
                                                 want_canonical=want_urls))
            return

        # GET /api/announcements/SYMBOL?limit=25&days=90
        if path.startswith('/api/announcements/'):
            sym = unquote(path[len('/api/announcements/'):].strip('/').split('/')[0]).upper()
            if not sym:
                self._json_response(400, {'error': 'pass a symbol: /api/announcements/RELIANCE'})
                return
            qs = parse_qs(urlparse(self.path).query)
            try:
                limit = int((qs.get('limit') or ['25'])[0])
            except ValueError:
                limit = 25
            try:
                offset = int((qs.get('offset') or ['0'])[0])
            except ValueError:
                offset = 0
            limit = max(1, min(limit, 1000))
            doc = nse_announcements(sym, 1000, (qs.get('days') or ['365'])[0])
            if not doc['total']:
                self._json_response(404, {'error': 'no announcements found', 'symbol': sym})
                return
            window = doc['items'][offset:offset + limit]
            self._json_response(200, {
                'symbol': sym,
                'total': doc['total'],
                'offset': offset,
                'count': len(window),
                'has_more': offset + len(window) < doc['total'],
                'source': doc['source'],
                'announcements': window,
            })
            return

        # GET /api/actions/SYMBOL — corporate actions, mainboard and SME
        if path.startswith('/api/actions/'):
            sym = unquote(path[len('/api/actions/'):].strip('/').split('/')[0]).upper()
            if not sym:
                self._json_response(400, {'error': 'pass a symbol: /api/actions/RELIANCE'})
                return
            qs = parse_qs(urlparse(self.path).query)
            start = (qs.get('from') or ['2015-01-01'])[0]
            end = (qs.get('to') or [None])[0]
            doc = corporate_actions(sym, start, end)
            if not doc['count']:
                self._json_response(200, dict(doc, note='No actions found in that window'))
                return
            self._json_response(200, doc)
            return

        # GET /api/indices                       latest snapshot, all indices
        #     /api/indices?date=2026-12-11       one session
        #     /api/indices?regime=1              add the Nifty 50 regime block
        if path == '/api/indices':
            qs = parse_qs(urlparse(self.path).query)
            wanted = (qs.get('date') or [None])[0]
            day, rows = mcp_index_snapshot(wanted)
            source = 'NSE MCP get_index_snapshot (live query)'
            if not rows:
                day, rows = index_snapshot(wanted)
                source = 'local store (MCP unreachable)'
            if not rows:
                self._json_response(503, {'error': 'index data unavailable'})
                return
            payload = {
                'date': day,
                'count': len(rows),
                'source': source,
                'indices': rows,
            }
            if (qs.get('regime') or ['0'])[0] in ('1', 'true', 'yes'):
                hist = index_history('Nifty 50', limit=260)
                payload['nifty50_regime'] = regime(hist)
            self._json_response(200, payload)
            return

        # GET /api/index/NIFTY 50?from=&to=&limit=   one index, dated history
        if path.startswith('/api/index/'):
            raw = unquote(path[len('/api/index/'):].strip('/').split('/')[0])
            if not raw:
                self._json_response(400, {'error': 'pass an index: /api/index/NIFTY%2050'})
                return
            qs = parse_qs(urlparse(self.path).query)
            try:
                limit = int((qs.get('limit') or ['500'])[0])
            except ValueError:
                limit = 500
            months = 12
            if qs.get('months'):
                try:
                    months = max(1, min(int(qs['months'][0]), 60))
                except ValueError:
                    months = 12
            # Served live from NSE's MCP so nothing has to be stored; the local
            # file store is the fallback when the endpoint is unreachable.
            bars = mcp_index_history(raw, months)
            source = 'NSE MCP get_index_history (live query)'
            if bars:
                # NSE's MCP history omits the special sessions (Budget Saturdays,
                # Muhurat) that the local index store carries, so fill those gaps.
                local = index_history(raw, bars[0]['date'], bars[-1]['date'], 3000)
                have = {b['date'] for b in bars}
                extra = [b for b in local if b['date'] not in have]
                if extra:
                    bars = sorted(bars + extra, key=lambda b: b['date'])
                    source += ' + local store for %d special session(s)' % len(extra)
            if not bars:
                bars = index_history(raw, (qs.get('from') or [None])[0],
                                     (qs.get('to') or [None])[0], max(1, min(limit, 3000)))
                source = 'local store (MCP unreachable)'
            if not bars:
                self._json_response(404, {'error': 'unknown index or no data', 'index': raw})
                return
            bars = bars[-max(1, min(limit, 3000)):]
            self._json_response(200, {
                'index': raw,
                'source': source,
                'from': bars[0]['date'], 'to': bars[-1]['date'],
                'count': len(bars),
                'regime': regime(bars),
                'bars': bars,
            })
            return

        # GET /api/depth/SYMBOL — five-level book with spread and imbalance
        if path.startswith('/api/depth/'):
            sym = unquote(path[len('/api/depth/'):].strip('/').split('/')[0]).upper()
            if not sym:
                self._json_response(400, {'error': 'pass a symbol: /api/depth/RELIANCE'})
                return
            q = kite_live(sym)
            if not q:
                self._json_response(503, {'error': 'broker unavailable or no token',
                                          'symbol': sym,
                                          'action': 'renew the token at the Azure Function /api/login'})
                return
            book = depth_summary(q.get('depth'))
            bids = [b for b in ((q.get('depth') or {}).get('buy') or []) if (b.get('qty') or 0) > 0]
            asks = [s for s in ((q.get('depth') or {}).get('sell') or []) if (s.get('qty') or 0) > 0]
            payload = dict(book)
            payload.update({
                'symbol': sym,
                'last': q.get('last'),
                'bid': bids, 'ask': asks,
                'as_of': q.get('as_of'),
                'source': q.get('source'),
                'note': ('Book is empty outside trading hours; Kite returns the last '
                         'snapshot with zeroed levels.'),
            })
            self._json_response(200, payload)
            return

        # GET /api/live/SYMBOL  and  /api/live?symbols=A,B
        if path == '/api/live' or path.startswith('/api/live/'):
            qs = parse_qs(urlparse(self.path).query)
            syms = []
            if path.startswith('/api/live/'):
                syms = [unquote(path[len('/api/live/'):].strip('/').split('/')[0]).upper()]
            elif qs.get('symbols'):
                syms = [s.strip().upper() for s in qs['symbols'][0].split(',') if s.strip()]
            if not syms:
                self._json_response(400, {'error': 'pass a symbol: /api/live/RELIANCE or ?symbols=A,B'})
                return
            if len(syms) > 25:
                self._json_response(400, {'error': 'at most 25 symbols per call'})
                return
            def _one(s):
                if ' ' in s or 'VIX' in s.upper():
                    return nse_index_live(s)
                return live_quote(s)
            data = {s: _one(s) for s in syms}
            if len(syms) == 1 and not data[syms[0]]:
                self._json_response(404, {'error': 'no quote for that symbol', 'symbol': syms[0]})
                return
            if len(syms) == 1:
                self._json_response(200, data[syms[0]])
                return
            self._json_response(200, {'count': sum(1 for v in data.values() if v),
                                      'quotes': data})
            return

        # GET /api/analyses
        if path == '/api/analyses':
            data = load_analyses()
            # Add slug field to each analysis
            for a in data.get('analyses', []):
                a['slug'] = a['file'].replace('.html', '')
            self._json_response(200, data)
            return

        # GET /api/analyses/:slug
        if len(parts) == 3 and parts[0] == 'api' and parts[1] == 'analyses':
            slug = parts[2]
            data = load_analyses()
            for a in data.get('analyses', []):
                if a['file'].replace('.html', '') == slug:
                    a['slug'] = slug
                    self._json_response(200, a)
                    return
            self._json_response(404, {'error': 'Not found'})
            return

        # GET /api/quote?symbols=RELIANCE.NS,ATHERENERG.NS
        if path == '/api/quote':
            qs = parse_qs(urlparse(self.path).query)
            raw = qs.get('symbols', [''])[0]
            symbols = [s.strip() for s in raw.split(',') if s.strip()][:50]
            self._json_response(200, {'quotes': get_quotes(symbols)})
            return

        # GET /api/subscribers
        if path == '/api/subscribers':
            subs = load_subs()
            self._json_response(200, {'count': len(subs)})
            return

        # GET /api/audio-index and /api/audio/<slug> -- article audio summaries.
        # Kept in audio_proxy.py so the container SAS stays server-side and never
        # appears in a page, a response body, or a redirect.
        if audio_proxy.try_handle(self, path, parts):
            return

        # GET /api/research/* -- the reader-requested research queue. Kept in its
        # own module so the column lists that keep a reader's note away from the
        # agent-facing responses live in one file.
        if research_queue.try_handle(self, path, parts, 'GET'):
            return

        self._json_response(404, {'error': 'Not found'})

    def do_HEAD(self):
        """Headers only. The audio proxy probes by HEAD; nginx needs this for /api/."""
        path = urlparse(self.path).path.rstrip('/')
        parts = self._parse_path(path)
        if audio_proxy.try_handle(self, path, parts, head_only=True):
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        path = urlparse(self.path).path.rstrip('/')
        body = self._read_body()

        log.info(f"POST {path}")

        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            self._json_response(400, {'error': 'Invalid JSON'})
            return

        # POST /api/subscribe
        if path == '/api/subscribe':
            subs = load_subs()
            subscription = data.get('subscription', {})
            endpoint = subscription.get('endpoint', '')

            existing = [s for s in subs if s.get('endpoint') == endpoint]
            if not existing:
                subs.append(subscription)
                save_subs(subs)
                log.info(f"New subscriber added. Total: {len(subs)}")
            else:
                log.info(f"Subscriber already exists. Total: {len(subs)}")

            self._json_response(200, {'status': 'ok', 'count': len(subs)})
            return

        # POST /api/verify
        if path == '/api/verify':
            subs = load_subs()
            endpoint = data.get('endpoint', '')
            valid = any(s.get('endpoint') == endpoint for s in subs)
            self._json_response(200, {'valid': valid})
            return

        # POST /api/unsubscribe
        if path == '/api/unsubscribe':
            subs = load_subs()
            endpoint = data.get('endpoint', '')
            subs = [s for s in subs if s.get('endpoint') != endpoint]
            save_subs(subs)
            log.info(f"Subscriber removed. Total: {len(subs)}")
            self._json_response(200, {'status': 'ok', 'count': len(subs)})
            return

        # POST /api/notify
        if path == '/api/notify':
            auth = self.headers.get('X-Auth-Token', '')
            # The token lives in the settings store, not in this file - the same
            # rule as the storage SAS. The literal after the `or` is only a
            # fallback, so a missing database row cannot lock the publish flow out.
            # Rotate with: python3.12 manage_settings.py set api.notify_token '<new>'
            expected = settings_store.get('api.notify_token') or 'PULKIT_VAULT_ADMIN'
            if auth != expected:
                self._json_response(403, {'error': 'Unauthorized'})
                return

            title = data.get('title', '📈 New Analysis Published')
            body = data.get('body', 'Check out the latest analysis on the vault.')
            url = data.get('url', '/')

            # Normalize relative URLs to the public domain so the notification
            # click always opens stocksfundamentals.online, never a cloudflared
            # tunnel / dev origin where a subscriber may have registered.
            PUBLIC_SITE = 'https://stocksfundamentals.online'
            if url.startswith('/'):
                url = PUBLIC_SITE + url
            elif url.startswith('http') and any(d in url for d in
                    ('trycloudflare.com', 'localhost', '127.0.0.1', '.workers.dev')):
                # Redirect tunnel/dev URLs back to the public site.
                parts = url.split('/', 3)
                url = PUBLIC_SITE + (('/' + parts[3]) if len(parts) > 3 else '/')

            subs = load_subs()
            sent = 0
            failed = 0
            expired = []

            for i, sub in enumerate(subs):
                success, result = send_push(sub, title, body, url)
                if success:
                    sent += 1
                    log.info(f"Sent to subscriber {i+1}/{len(subs)}: {result}")
                elif result == 'expired':
                    failed += 1
                    expired.append(i)
                else:
                    failed += 1

            if expired:
                subs = [s for i, s in enumerate(subs) if i not in expired]
                save_subs(subs)
                log.info(f"Removed {len(expired)} expired subscriptions")

            self._json_response(200, {
                'status': 'ok',
                'sent': sent,
                'failed': failed,
                'expired_removed': len(expired),
                'total_remaining': len(subs)
            })
            return

        # POST /api/research/*
        parts = self._parse_path(path)
        if research_queue.try_handle(self, path, parts, 'POST', data):
            return

        self._json_response(404, {'error': 'Not found'})

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'POST, GET, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, X-Auth-Token')
        self.end_headers()


def _intraday_warmer():
    """Keep today's 5-minute bars warm during market hours.

    A 500-symbol scan took ~7 minutes of live Kite calls, so breakout signals
    were already older than the client's 30-minute limit by the time the entry
    check ran. Pulling the universe continuously means the batch endpoint
    answers from the archive in milliseconds.
    """
    sym_file = os.path.expanduser("~/.hermes/state/intraday-symbols.txt")
    while True:
        try:
            now = dt.datetime.now(IST)
            if now.weekday() < 5 and dt.time(9, 14) <= now.time() <= dt.time(15, 33):
                if os.path.exists(sym_file):
                    syms = [l.strip().upper() for l in open(sym_file) if l.strip()]
                    # The scanner asks for ~900 names, not just the Nifty-500
                    # list; anything it touched today belongs in the warm pool
                    # or it stays frozen at the first bar it got.
                    try:
                        _con = sqlite3.connect("file:%s?mode=ro" % INTRADAY_PATH,
                                               uri=True, timeout=10)
                        _seen = {r[0] for r in _con.execute(
                            "SELECT DISTINCT symbol FROM bars WHERE ts LIKE ?",
                            (now.date().isoformat() + "%",)).fetchall()}
                        _con.close()
                        syms = sorted(set(syms) | _seen)
                    except Exception:                    # noqa: BLE001
                        pass
                    # One thread per few symbols: with 4 concurrent calls the
                    # Azure hop pipelines (measured 8 parallel in 1.8s vs 5.4s
                    # serial), so a full pass fits in ~3 minutes instead of ~8.
                    from concurrent.futures import ThreadPoolExecutor

                    def _warm_one(sym):
                        if time.time() < _DEMAND_UNTIL["at"]:
                            return          # a request needs the rate budget first
                        st = _LIVE_FETCH.get(sym)
                        if st and (time.time() - st["at"]) < 240:
                            return          # fresh enough; feed the stale ones
                        try:
                            _live_intraday(sym, "5minute", now.date().isoformat())
                        except Exception:                # noqa: BLE001
                            pass

                    with ThreadPoolExecutor(max_workers=6) as pool:
                        list(pool.map(_warm_one, syms))
        except Exception as exc:                             # noqa: BLE001
            log.warning("intraday warmer: %s", exc)
        time.sleep(3)


if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8081
    class _Server(ThreadingHTTPServer):
        # socketserver's default listen backlog is 5; a scanner fan-out of 20-40
        # concurrent requests then dropped SYNs and looked like a dead server.
        request_queue_size = 256
        allow_reuse_address = True

    _rc_load()
    __import__("threading").Thread(target=_results_fetch_worker, daemon=True).start()
    server = _Server(('0.0.0.0', port), Handler)
    server.daemon_threads = True
    __import__("threading").Thread(target=_intraday_warmer, daemon=True).start()
    __import__("threading").Thread(target=_intraday_refresh_worker, daemon=True).start()
    __import__("threading").Thread(target=_results_prewarmer, daemon=True).start()
    log.info(f"📡 API + Notification server running on port {port}")
    log.info(f"   {len(load_subs())} subscriber(s) loaded")
    log.info(f"   GET  /api/analyses          - List all analyses")
    log.info(f"   GET  /api/analyses/:slug     - Get single analysis")
    log.info(f"   POST /api/subscribe          - Save subscription")
    log.info(f"   POST /api/verify             - Verify subscription")
    log.info(f"   POST /api/unsubscribe        - Remove subscription")
    log.info(f"   POST /api/notify             - Send notification")
    log.info(f"   GET  /api/subscribers        - Count subscribers")
    server.serve_forever()
