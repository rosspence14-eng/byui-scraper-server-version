#!/usr/bin/env python3
"""
BYUI Surplus Store scraper.

Scrapes the live surplus listing at https://web.byui.edu/SurplusList/ and
extracts every item: item number, quantity, description, condition, price,
unit of measure, sale type (Quick sale vs. Bid), and image/bid links.

Usage:
    python byui_surplus_scraper.py                 # print a table to stdout
    python byui_surplus_scraper.py --json out.json # write JSON
    python byui_surplus_scraper.py --csv out.csv   # write CSV
    python byui_surplus_scraper.py --json out.json --csv out.csv
    python byui_surplus_scraper.py --filter "imac" # only rows whose description matches

No login required; the listing is public.
"""

import argparse
import csv
import json
import re
import sys
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://web.byui.edu/SurplusList/"
GRID_ID = "AppsDevMainBodyPlaceHolder_GridView1"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    )
}
TIMEOUT = 30


def fetch_html(url=BASE_URL, session=None):
    """Fetch the listing page HTML."""
    s = session or requests
    resp = s.get(url, headers=HEADERS, timeout=TIMEOUT)
    resp.raise_for_status()
    return resp.text


def parse_price(text):
    """'$4,995.00' -> 4995.0 ; '$825.00' -> 825.0 ; '' -> None"""
    if not text:
        return None
    m = re.search(r"[\d,]+(?:\.\d+)?", text)
    if not m:
        return None
    return float(m.group(0).replace(",", ""))


def clean(text):
    """Collapse whitespace and strip tags are already removed by get_text."""
    return re.sub(r"\s+", " ", text or "").strip()


def link_attribute_text(link):
    """Return the URL-like attributes commonly used by this ASP.NET page."""
    if link is None:
        return ""
    values = []
    for name in ("href", "onclick"):
        value = link.get(name)
        if value:
            values.append(value)
    return " ".join(values)


def find_query_value(link, name):
    """Extract a numeric query value from an href or JavaScript onclick."""
    source = link_attribute_text(link)
    match = re.search(
        rf"(?:[?&]|\b){re.escape(name)}\s*=\s*['\"]?(\d+)",
        source,
        flags=re.IGNORECASE,
    )
    return match.group(1) if match else None


def extract_items(html):
    """Parse the GridView into a list of item dicts."""
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table", id=GRID_ID)
    if table is None:
        # Fallback: find the table whose header includes "Item Number"
        for t in soup.find_all("table"):
            th = t.find("th")
            if th and "Item Number" in th.get_text():
                table = t
                break
    if table is None:
        raise RuntimeError("Could not locate the surplus GridView table.")

    items = []
    # Data rows are <tr> that contain <td> (the header row uses <th>).
    for tr in table.find_all("tr"):
        cells = tr.find_all("td")
        if len(cells) < 7:
            continue  # header or non-data row

        # 8 columns: item#, qty, desc, condition, price, uom, saleType, images
        item_number = clean(cells[0].get_text())
        qty = clean(cells[1].get_text())
        description = clean(cells[2].get_text())
        condition = clean(cells[3].get_text())
        price_text = clean(cells[4].get_text())
        unit_of_measure = clean(cells[5].get_text())
        sale_type_cell = cells[6]
        images_cell = cells[7] if len(cells) > 7 else None

        # Sale type: "Quick" or a link "Bid"
        bid_link = sale_type_cell.find("a")
        if bid_link:
            sale_type = "Bid"
            bid_item_number = find_query_value(bid_link, "ItemNumber") or item_number
            bid_url = f"{BASE_URL}Bids.aspx?ItemNumber={bid_item_number}"
        else:
            sale_type = "Quick"
            bid_url = None

        # Image link
        image_url = None
        if images_cell is not None:
            img_link = images_cell.find("a")
            if img_link:
                image_item_id = find_query_value(img_link, "ItemId")
                if image_item_id:
                    image_url = f"{BASE_URL}DisplayImages.aspx?ItemId={image_item_id}"

        # Skip rows that aren't real items (e.g. the "open hours" note row)
        if not item_number.isdigit():
            continue

        items.append({
            "item_number": item_number,
            "qty": int(qty) if qty.isdigit() else qty,
            "description": description,
            "condition": condition,
            "price": parse_price(price_text),
            "price_text": price_text,
            "unit_of_measure": unit_of_measure,
            "sale_type": sale_type,
            "bid_url": bid_url,
            "image_url": image_url,
        })
    return items


def scrape(session=None):
    html = fetch_html(BASE_URL, session=session)
    items = extract_items(html)
    return items


def filter_items(items, needle):
    if not needle:
        return items
    needle = needle.lower()
    return [
        it for it in items
        if needle in it["description"].lower()
        or needle in it.get("condition", "").lower()
        or needle in it.get("item_number", "")
    ]


def print_table(items):
    if not items:
        print("(no items found)")
        return
    header = f"{'ITEM#':<8} {'QTY':<4} {'COND':<6} {'PRICE':>10} {'TYPE':<6}  DESCRIPTION"
    print(header)
    print("-" * len(header))
    for it in items:
        price = it["price"]
        price_str = f"${price:,.2f}" if price is not None else "-"
        desc = it["description"]
        if len(desc) > 60:
            desc = desc[:57] + "..."
        print(f"{it['item_number']:<8} {str(it['qty']):<4} {it['condition']:<6} {price_str:>10} {it['sale_type']:<6}  {desc}")


def main():
    ap = argparse.ArgumentParser(description="Scrape BYUI Surplus Store listings.")
    ap.add_argument("--json", metavar="FILE", help="write results to a JSON file")
    ap.add_argument("--csv", metavar="FILE", help="write results to a CSV file")
    ap.add_argument("--filter", metavar="TEXT", help="only rows matching TEXT (case-insensitive)")
    ap.add_argument("--quiet", action="store_true", help="do not print the table to stdout")
    args = ap.parse_args()

    session = requests.Session()
    items = scrape(session=session)
    items = filter_items(items, args.filter)

    scraped_at = datetime.now(timezone.utc).isoformat()

    if not args.quiet:
        print_table(items)
        print(f"\n{len(items)} item(s) scraped at {scraped_at}")

    if args.json:
        payload = {"scraped_at": scraped_at, "source": BASE_URL, "count": len(items), "items": items}
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        print(f"Wrote {len(items)} item(s) to {args.json}")

    if args.csv:
        fields = ["item_number", "qty", "description", "condition", "price",
                  "price_text", "unit_of_measure", "sale_type", "bid_url", "image_url"]
        with open(args.csv, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            for it in items:
                writer.writerow(it)
        print(f"Wrote {len(items)} item(s) to {args.csv}")


if __name__ == "__main__":
    main()
