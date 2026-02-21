"""
Scrape 99.co Singapore rental listings.
Uses Requests + BeautifulSoup first; falls back to Playwright if content is JS-rendered.
"""

import re
import sys
import time
import csv
from pathlib import Path

import requests
from bs4 import BeautifulSoup
import pandas as pd

# Optional Playwright (used only if Requests gets no listings)
PLAYWRIGHT_AVAILABLE = False
try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    pass

BASE_URL = "https://www.99.co/singapore/rent"
PAGE_SIZE = 36
DELAY_SECONDS = 2
OUTPUT_CSV = Path(__file__).resolve().parent / "singapore_rentals.csv"
# Set to a positive int to cap pages (e.g. for testing); None = no limit
MAX_PAGES: int | None = None

# Headers to look like a browser when using Requests
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
}


def get_page_url(page_num: int) -> str:
    return f"{BASE_URL}?page_num={page_num}&page_size={PAGE_SIZE}"


def fetch_with_requests(page_num: int) -> str | None:
    url = get_page_url(page_num)
    try:
        r = requests.get(url, headers=HEADERS, timeout=30)
        r.raise_for_status()
        return r.text
    except Exception as e:
        print(f"  Requests error (page {page_num}): {e}")
        return None


def fetch_with_playwright(page_num: int, page) -> str | None:
    url = get_page_url(page_num)
    try:
        page.goto(url, wait_until="networkidle", timeout=30000)
        return page.content()
    except Exception as e:
        print(f"  Playwright error (page {page_num}): {e}")
        return None


def parse_listings_from_html(html: str) -> list[dict]:
    """Extract listing dicts from HTML. Each dict has price_sgd, district, size_sqft, bedrooms."""
    soup = BeautifulSoup(html, "html.parser")
    listings = []

    # 99.co may use various structures; find blocks that look like listing cards
    # Strategy: find elements containing the monthly price pattern, then get the card container
    price_re = re.compile(r"S\$\s*([\d,]+)\s*/mo", re.IGNORECASE)
    sqft_re = re.compile(r"([\d,]+)\s*sqft", re.IGNORECASE)
    # Beds: "3+1 Beds", "1 Bed", "Master Room", "Common Room", "Studio"
    beds_re = re.compile(
        r"(\d+\+\d+)\s*Beds?|(\d+)\s*Bed(?:s)?|(Master\s*Room|Common\s*Room|Studio)",
        re.IGNORECASE,
    )
    # Location: often in title "for Rent in LOCATION" or "in DISTRICT"
    location_re = re.compile(r"(?:for\s+rent\s+in|in)\s+([^·\n\-]+?)(?:\s*[-·]|\s*$)", re.IGNORECASE)

    def text_of(el):
        return el.get_text(separator=" ", strip=True) if el else ""

    # Try to find listing cards: 99.co might use data-testid, or a wrapper with listing link
    cards = []
    # Option 1: links to listing detail (each card usually has one main link)
    listing_links = soup.select('a[href*="/singapore/rent/"]')
    seen = set()
    category_tails = ("/condos-apartments", "/hdb", "/rooms", "/houses", "/studios", "/commercial")
    for a in listing_links:
        href = a.get("href", "") or ""
        # Skip category/filter links (exact path or with query string)
        path = href.split("?")[0].rstrip("/")
        if any(path.endswith(tail) for tail in category_tails):
            continue
        # Keep links that look like listing slugs (e.g. /rent/some-building-name-123)
        if "rent/" in href and href.count("/") >= 4:
            card = a
            for _ in range(15):
                if card in seen:
                    break
                # Prefer a parent that contains price pattern
                t = text_of(card)
                if price_re.search(t) and (sqft_re.search(t) or "Bed" in t or "Room" in t or "Studio" in t):
                    seen.add(card)
                    cards.append(card)
                    break
                card = card.parent
                if not card or card.name == "body":
                    break

    # Option 2: if no cards from links, find by price pattern and walk up to a block
    if not cards:
        for el in soup.find_all(string=price_re):
            parent = el.parent
            for _ in range(20):
                if not parent or parent.name == "body":
                    break
                t = text_of(parent)
                if price_re.search(t) and len(t) > 50 and (sqft_re.search(t) or "Bed" in t or "Room" in t):
                    if parent not in seen:
                        seen.add(parent)
                        cards.append(parent)
                    break
                parent = parent.parent

    for card in cards:
        text = text_of(card)
        price_m = price_re.search(text)
        sqft_m = sqft_re.search(text)
        beds_m = beds_re.search(text)
        loc_m = location_re.search(text)

        price_sgd = None
        if price_m:
            price_sgd = int(price_m.group(1).replace(",", ""))

        size_sqft = None
        if sqft_m:
            size_sqft = int(sqft_m.group(1).replace(",", ""))

        bedrooms = None
        if beds_m:
            g = beds_m.groups()
            if g[0]:
                bedrooms = g[0].strip()  # e.g. 3+1
            elif g[1]:
                bedrooms = g[1].strip()  # e.g. 1
            elif g[2]:
                bedrooms = g[2].strip()  # Master Room, Common Room, Studio

        district = (loc_m.group(1).strip() if loc_m else "").strip() or None
        if not district and " for Rent in " in text:
            # Fallback: take substring after " for Rent in "
            idx = text.find(" for Rent in ")
            if idx != -1:
                rest = text[idx + len(" for Rent in ") :]
                district = rest.split("·")[0].split("\n")[0].strip() or None

        if price_sgd is not None:
            listings.append({
                "price_sgd": price_sgd,
                "district": district or "",
                "size_sqft": size_sqft,
                "bedrooms": bedrooms or "",
            })

    return listings


def scrape_all_pages(use_playwright: bool, first_html: str | None = None, max_pages: int | None = MAX_PAGES) -> list[dict]:
    """Scrape all pages. If first_html is provided (Requests path), use it for page 1 and skip re-fetch."""
    all_listings = []
    page_num = 1

    if use_playwright and PLAYWRIGHT_AVAILABLE:
        print("Using Playwright (headless browser)...")
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            try:
                while True:
                    if max_pages is not None and page_num > max_pages:
                        break
                    html = fetch_with_playwright(page_num, page)
                    if not html:
                        break
                    batch = parse_listings_from_html(html)
                    if not batch:
                        break
                    all_listings.extend(batch)
                    print(f"  Page {page_num}: {len(batch)} listings (total: {len(all_listings)})")
                    page_num += 1
                    time.sleep(DELAY_SECONDS)
                browser.close()
            except Exception as e:
                print(f"  Playwright scrape error: {e}")
                try:
                    browser.close()
                except Exception:
                    pass
    else:
        print("Using Requests + BeautifulSoup...")
        while True:
            if max_pages is not None and page_num > max_pages:
                break
            html = first_html if (page_num == 1 and first_html) else fetch_with_requests(page_num)
            first_html = None  # use only once
            if not html:
                break
            batch = parse_listings_from_html(html)
            if not batch:
                break
            all_listings.extend(batch)
            print(f"  Page {page_num}: {len(batch)} listings (total: {len(all_listings)})")
            page_num += 1
            time.sleep(DELAY_SECONDS)

    return all_listings


def main() -> None:
    print("99.co Singapore rental scraper\n")

    # Max budget: from CLI arg (e.g. uv run python scraper.py 5000 [max_pages]) or prompt
    max_pages_arg: int | None = None
    if len(sys.argv) > 1:
        try:
            max_budget = int(sys.argv[1].replace(",", ""))
            if max_budget <= 0:
                print("Please provide a positive budget.")
                sys.exit(1)
            print(f"Using maximum monthly budget: S$ {max_budget:,}\n")
            if len(sys.argv) > 2:
                max_pages_arg = int(sys.argv[2])
        except ValueError:
            print("Usage: python scraper.py [max_budget_sgd] [max_pages]")
            sys.exit(1)
    else:
        while True:
            try:
                budget_str = input("Enter your maximum monthly budget in SGD (e.g. 3000): ").strip()
                if not budget_str:
                    print("Please enter a number.")
                    continue
                max_budget = int(budget_str.replace(",", ""))
                if max_budget <= 0:
                    print("Please enter a positive number.")
                    continue
                break
            except ValueError:
                print("Please enter a valid number.")

    # Try Requests first
    print("\nFetching first page with Requests...")
    first_html = fetch_with_requests(1)
    use_playwright = False
    if first_html:
        first_batch = parse_listings_from_html(first_html)
        if not first_batch:
            use_playwright = True
            print("No listings found with Requests (page may need JavaScript).")
        else:
            print(f"Found {len(first_batch)} listings on first page; using Requests.")
    else:
        use_playwright = True
        print("Requests failed; will use Playwright.")

    if use_playwright and not PLAYWRIGHT_AVAILABLE:
        print("Playwright not available. Install with: uv add playwright && uv run playwright install")
        return

    # Scrape all pages (pass first page HTML when using Requests to avoid double fetch)
    first_html_to_use = None if use_playwright else first_html
    all_listings = scrape_all_pages(use_playwright, first_html_to_use, max_pages=max_pages_arg)

    if not all_listings:
        print("No listings scraped. Check the site structure or try again.")
        return

    # Filter by budget, sort by price
    within_budget = [d for d in all_listings if d["price_sgd"] <= max_budget]
    within_budget.sort(key=lambda x: x["price_sgd"])

    # Add price_per_sqft where size is available
    for row in within_budget:
        if row.get("size_sqft") and row["size_sqft"] and row["size_sqft"] > 0:
            row["price_per_sqft"] = round(row["price_sgd"] / row["size_sqft"], 2)
        else:
            row["price_per_sqft"] = ""

    # Export CSV
    columns = ["price_sgd", "district", "size_sqft", "bedrooms", "price_per_sqft"]
    df = pd.DataFrame(within_budget)
    for c in columns:
        if c not in df.columns:
            df[c] = ""
    df = df[columns]
    df.to_csv(OUTPUT_CSV, index=False, encoding="utf-8")
    print(f"\nExported {len(within_budget)} listings to {OUTPUT_CSV}")

    # Summary
    print("\n--- Summary ---")
    print(f"Total listings found (all pages): {len(all_listings)}")
    print(f"Within your budget (<= S$ {max_budget:,}): {len(within_budget)}")
    print("\n5 cheapest options (within budget):")
    for i, row in enumerate(within_budget[:5], 1):
        loc = row.get("district") or "—"
        sqft = row.get("size_sqft") or "—"
        beds = row.get("bedrooms") or "—"
        psf = row.get("price_per_sqft") if row.get("price_per_sqft") != "" else "—"
        print(f"  {i}. S$ {row['price_sgd']:,}/mo  |  {loc}  |  {sqft} sqft  |  {beds}  |  S$ {psf}/psf")


if __name__ == "__main__":
    main()
