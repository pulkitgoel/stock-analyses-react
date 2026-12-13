#!/usr/bin/env python3.12
"""Watch Zerodha's charge page for rate changes.

Charges change by circular, not by day, so a monthly look is enough. This prints
only when a number moved — empty output means nothing changed and nothing is
sent.
"""

import hashlib
import html as _html
import json
import os
import re
import sys
import urllib.request

URL = "https://zerodha.com/charges/"
STATE = "/var/www/stock-analyses/data/zerodha_charges_seen.json"

# The numbers that actually move the cost of an equity trade.
PATTERNS = {
    "brokerage_intraday_pct": r"0\.03%",
    "brokerage_cap": r"Rs\.?\s*20|₹\s*20|₹20",
    "stt_delivery": r"0\.1%",
    "stt_intraday_sell": r"0\.025%",
    "stt_futures_sell": r"0\.05%",
    "stt_options_sell": r"0\.15%",
    "txn_nse_equity": r"0\.0030?7%",
    "txn_nse_futures": r"0\.00183%",
    "txn_nse_options": r"0\.03553%",
    "stamp_delivery": r"0\.015%",
    "stamp_intraday": r"0\.003%",
    "gst": r"18%",
    "sebi": r"10\s*/\s*crore",
    "dp_charge": r"15\.34",
}


def fetch() -> str:
    req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        return resp.read().decode("utf-8", "ignore")


def main() -> int:
    try:
        html = fetch()
    except Exception as exc:                              # noqa: BLE001
        print("Zerodha charges page unreachable: %s" % str(exc)[:120])
        return 0

    text = _html.unescape(html)          # the page writes % as &#37;
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    found = {k: bool(re.search(p, text)) for k, p in PATTERNS.items()}
    digest = hashlib.sha256(json.dumps(found, sort_keys=True).encode()).hexdigest()[:16]

    previous = {}
    if os.path.exists(STATE):
        try:
            with open(STATE) as fh:
                previous = json.load(fh)
        except ValueError:
            previous = {}

    old = previous.get("found") or {}
    changed = [k for k in found if old.get(k) != found[k]]
    missing = [k for k, v in found.items() if not v]

    with open(STATE, "w") as fh:
        json.dump({"digest": digest, "found": found, "url": URL}, fh, indent=1)

    if not previous:
        return 0                     # first run establishes the baseline
    if not changed and not missing:
        return 0                     # silent: nothing moved

    lines = ["Zerodha charges changed — review data/broker_charges.json", ""]
    for k in changed:
        lines.append("%s: %s -> %s" % (k, old.get(k), found[k]))
    if missing:
        lines.append("")
        lines.append("Patterns no longer matching (page rewritten?): " + ", ".join(missing))
    lines.append("")
    lines.append(URL)
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
