#!/usr/bin/env python3
"""
BYUI Surplus change watcher.

Scrapes the live listing, compares it against the previous snapshot (kept in
a JSON state file), and reports what changed: new items, removed items, and
items whose price/condition/qty/sale-type changed. Then saves the new snapshot.

State file (default: surplus_state.json) holds the last-scraped items keyed by
item_number. First run just stores a baseline and reports "baseline created".

Usage:
    python byui_surplus_watch.py                  # scrape + diff + report
    python byui_surplus_watch.py --state my.json  # custom state file
    python byui_surplus_watch.py --quiet          # only print if something changed
    python byui_surplus_watch.py --json out.json  # also dump the full current listing

Exit code is always 0 (so schedulers don't treat a normal run as a failure).
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone

# Import the scraper's functions (same directory).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from byui_surplus_scraper import scrape, BASE_URL  # noqa: E401


def load_state(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


def save_state(path, items, scraped_at):
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"scraped_at": scraped_at, "source": BASE_URL,
                   "count": len(items), "items": items}, f, indent=2,
                  ensure_ascii=False)


def key_items(items):
    return {it["item_number"]: it for it in items}


def diff(old_items, new_items):
    old = key_items(old_items)
    new = key_items(new_items)

    added = [new[k] for k in new if k not in old]
    removed = [old[k] for k in old if k not in new]

    changed = []
    for k in new.keys() & old.keys():
        o, n = old[k], new[k]
        fields = []
        if o.get("price") != n.get("price"):
            fields.append(("price", o.get("price_text"), n.get("price_text")))
        if o.get("condition") != n.get("condition"):
            fields.append(("condition", o.get("condition"), n.get("condition")))
        if o.get("qty") != n.get("qty"):
            fields.append(("qty", o.get("qty"), n.get("qty")))
        if o.get("sale_type") != n.get("sale_type"):
            fields.append(("sale_type", o.get("sale_type"), n.get("sale_type")))
        if fields:
            changed.append({"item": n, "changes": fields})

    return added, removed, changed


def fmt_price(v):
    return f"${v:,.2f}" if isinstance(v, (int, float)) else (v or "-")


def report(added, removed, changed, scraped_at):
    lines = [f"BYUI Surplus change report — {scraped_at}"]
    total = len(added) + len(removed) + len(changed)
    if total == 0:
        lines.append("No changes since last scrape.")
        return "\n".join(lines), False

    lines.append(f"{total} change(s): {len(added)} new, {len(removed)} removed, {len(changed)} modified")

    if added:
        lines.append("\nNEW ITEMS:")
        for it in added:
            lines.append(f"  + #{it['item_number']}  {fmt_price(it['price']):>10}  "
                         f"{it['sale_type']:<5} {it['description'][:70]}")

    if removed:
        lines.append("\nREMOVED ITEMS:")
        for it in removed:
            lines.append(f"  - #{it['item_number']}  {fmt_price(it['price']):>10}  "
                         f"{it['description'][:70]}")

    if changed:
        lines.append("\nCHANGED ITEMS:")
        for c in changed:
            it = c["item"]
            lines.append(f"  ~ #{it['item_number']}  {it['description'][:60]}")
            for field, old, new in c["changes"]:
                lines.append(f"      {field}: {old!r} -> {new!r}")

    return "\n".join(lines), True


def main():
    ap = argparse.ArgumentParser(description="Watch BYUI Surplus listings for changes.")
    ap.add_argument("--state", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "surplus_state.json"),
        help="path to the state/snapshot file (default: surplus_state.json next to the script)")
    ap.add_argument("--quiet", action="store_true", help="only print when something changed")
    ap.add_argument("--json", metavar="FILE", help="also write the full current listing to FILE")
    args = ap.parse_args()

    items = scrape()
    scraped_at = datetime.now(timezone.utc).isoformat()

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"scraped_at": scraped_at, "source": BASE_URL,
                       "count": len(items), "items": items}, f, indent=2,
                       ensure_ascii=False)

    old = load_state(args.state)
    if old is None:
        save_state(args.state, items, scraped_at)
        msg = f"Baseline created: {len(items)} item(s) saved to {args.state} at {scraped_at}"
        has_changes = True
    else:
        added, removed, changed = diff(old.get("items", []), items)
        msg, has_changes = report(added, removed, changed, scraped_at)
        save_state(args.state, items, scraped_at)

    if has_changes or not args.quiet:
        print(msg)


if __name__ == "__main__":
    main()
