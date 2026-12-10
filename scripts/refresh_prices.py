"""
refresh_prices.py

Runs daily (via GitHub Actions) to:
  1. Read data/cases.json for case and item contents
  2. Fetch the lowest Steam Community Market price for every item
     across all (available) wear conditions
  3. Calculate a float-weighted average price per item (accounting for
     the probability of each wear dropping)
  4. Apply Steam's 15% market cut (multiply by 0.85)
  5. Write results to data/prices.json

"""

import argparse
import json
import time
from pathlib import Path

import httpx

# Paths ─────────────────────────────────────────────────────────────────────

ROOT       = Path(__file__).parent.parent
CASES_PATH = ROOT / "data" / "cases.json"
DATA_DIR   = ROOT / "data"

# Constants ─────────────────────────────────────────────────────────────────

STEAM_MARKET_URL = "https://steamcommunity.com/market/priceoverview/"
APP_ID           = "730"
CURRENCY         = "1"
STEAM_CUT        = 0.85
REQUEST_DELAY    = 5.0

# Rate-limit handling: Steam returns HTTP 429 when we request too fast.
# Retry a few times with increasing waits, then give up on that item.
# If several items in a row are given up because of rate limiting, Steam is
# blocking us outright, so stop the case early instead of hanging for hours.
MAX_RETRIES              = 4
RETRY_BACKOFF            = [30, 60, 120, 240]  # seconds to wait before each retry
MAX_CONSECUTIVE_BLOCKED  = 3


class RateLimited(Exception):
    """Raised when Steam keeps rate-limiting after all retries."""


class SteamBlocked(Exception):
    """Raised when too many items in a row were rate-limited."""


_consecutive_blocked = 0

WEAR_THRESHOLDS = [
    ("Factory New",    0.00, 0.07),
    ("Minimal Wear",   0.07, 0.15),
    ("Field-Tested",   0.15, 0.38),
    ("Well-Worn",      0.38, 0.45),
    ("Battle-Scarred", 0.45, 1.00),
]

RARITY_RATES = {
    "Mil-Spec Grade": 0.7992,
    "Restricted":     0.1598,
    "Classified":     0.0320,
    "Covert":         0.0064,
}

# Steam fetching ────────────────────────────────────────────────────────────

def fetch_lowest_price(client: httpx.Client, market_hash_name: str) -> float | None:
    """Return the item's lowest price, or None if it has no listing or the
    request failed. Raises SteamBlocked if Steam keeps rate-limiting us."""
    global _consecutive_blocked

    try:
        price = _fetch_with_retries(client, market_hash_name)
    except RateLimited:
        _consecutive_blocked += 1
        print(f"    Still rate limited after {MAX_RETRIES} retries, skipping: {market_hash_name}")
        if _consecutive_blocked >= MAX_CONSECUTIVE_BLOCKED:
            raise SteamBlocked(
                f"{_consecutive_blocked} items in a row were rate limited"
            )
        return None

    _consecutive_blocked = 0
    return price


def _fetch_with_retries(client: httpx.Client, market_hash_name: str) -> float | None:
    for attempt in range(MAX_RETRIES + 1):
        result = _fetch_once(client, market_hash_name)
        if result is not RateLimited:
            return result
        if attempt < MAX_RETRIES:
            wait = RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)]
            print(f"    Rate limited. Waiting {wait} seconds (retry {attempt + 1}/{MAX_RETRIES})...")
            time.sleep(wait)
    raise RateLimited(market_hash_name)


def _fetch_once(client: httpx.Client, market_hash_name: str):
    """One request. Returns a price, None, or the RateLimited class as a sentinel."""
    try:
        response = client.get(
            STEAM_MARKET_URL,
            params={
                "appid":            APP_ID,
                "currency":         CURRENCY,
                "market_hash_name": market_hash_name,
            },
            timeout=10,
        )

        if response.status_code == 429:
            return RateLimited

        if response.status_code != 200:
            print(f"    HTTP {response.status_code} for: {market_hash_name}")
            return None

        data = response.json()

        if not data.get("success"):
            return None

        price_str = data.get("lowest_price") or data.get("median_price")
        if not price_str:
            return None

        return parse_price(price_str)

    except Exception as e:
        print(f"    Error fetching '{market_hash_name}': {e}")
        return None


def parse_price(price_str: str) -> float:
    return float(price_str.replace("$", "").replace(",", ""))


# Float / wear probability math ─────────────────────────────────────────────

def compute_wear_probabilities(min_float: float, max_float: float) -> dict[str, float]:
    total_range = max_float - min_float
    if total_range <= 0:
        return {}

    probabilities = {}
    for wear_name, wear_min, wear_max in WEAR_THRESHOLDS:
        overlap = max(0.0, min(wear_max, max_float) - max(wear_min, min_float))
        if overlap > 0:
            probabilities[wear_name] = overlap / total_range

    return probabilities


# Price computation ─────────────────────────────────────────────────────────

def compute_weighted_price(
    client:      httpx.Client,
    base_name:   str,
    wear_probs:  dict[str, float],
    valid_wears: list[str],
    stattrak:    bool = False,
) -> float | None:
    prefix = "StatTrak\u2122 " if stattrak else ""
    weighted_sum           = 0.0
    total_prob_with_prices = 0.0

    for wear in valid_wears:
        prob = wear_probs.get(wear, 0.0)
        if prob == 0:
            continue

        hash_name = f"{prefix}{base_name} ({wear})"
        print(f"    Fetching: {hash_name}")

        price = fetch_lowest_price(client, hash_name)
        time.sleep(REQUEST_DELAY)

        if price is None:
            print(f"      -> No listing, skipping wear")
            continue

        print(f"      -> ${price:.2f}")
        weighted_sum           += prob * price
        total_prob_with_prices += prob

    if total_prob_with_prices == 0:
        return None

    normalised_price = (weighted_sum / total_prob_with_prices) * STEAM_CUT
    return round(normalised_price, 6)


# Process a single case ─────────────────────────────────────────────────────

def process_case(case: dict, client: httpx.Client) -> dict:
    """Fetch prices for one case. If Steam blocks us part-way, re-raises
    SteamBlocked carrying the prices fetched so far as its second argument."""
    prices = {}
    try:
        _process_case(case, client, prices)
    except SteamBlocked as e:
        raise SteamBlocked(e.args[0], prices) from None
    return prices


def _process_case(case: dict, client: httpx.Client, prices: dict) -> None:
    case_name = case["name"]
    case_hash = case["market_hash_name"]

    print(f"\n{'='*60}")
    print(f"Case: {case_name}")
    print(f"{'='*60}")

    # Case price
    print(f"  Fetching case price: {case_hash}")
    # Without the case price the case can't be priced at all, so a rate limit
    # here stops the case (with a warning) rather than silently skipping it.
    try:
        case_price = _fetch_with_retries(client, case_hash)
    except RateLimited:
        raise SteamBlocked("rate limited fetching the case price")
    time.sleep(REQUEST_DELAY)

    if case_price is None:
        print(f"  No listing for case, skipping entire case")
        return

    print(f"  Case price: ${case_price:.2f}")
    prices[case_hash] = round(case_price, 6)

    for item in case["items"]:
        item_name   = item["name"]
        min_float   = item["min_float"]
        max_float   = item["max_float"]
        valid_wears = item["wears"]
        has_st      = item["stattrak"]

        print(f"\n  Item: {item_name}")

        wear_probs = compute_wear_probabilities(min_float, max_float)

        # Normal version
        normal_price = compute_weighted_price(
            client, item_name, wear_probs, valid_wears, stattrak=False
        )
        if normal_price is not None:
            prices[item_name] = normal_price
            print(f"  -> Normal weighted price (after cut): ${normal_price:.4f}")
        else:
            print(f"  -> No listings for any wear, skipping item")

        # StatTrak version
        if has_st:
            st_price = compute_weighted_price(
                client, item_name, wear_probs, valid_wears, stattrak=True
            )
            if st_price is not None:
                prices[f"StatTrak\u2122 {item_name}"] = st_price
                print(f"  -> StatTrak weighted price (after cut): ${st_price:.4f}")
            else:
                print(f"  -> No StatTrak listings, skipping")


# Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    group  = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--case-index", type=int, help="Index of the case to process")
    group.add_argument("--all", action="store_true", help="Process all cases sequentially")
    args = parser.parse_args()

    cases_data = json.loads(CASES_PATH.read_text())
    cases      = cases_data["cases"]
    print(f"Loaded {len(cases)} cases from cases.json")

    if args.all:
        indices = list(range(len(cases)))
    else:
        if args.case_index < 0 or args.case_index >= len(cases):
            print(f"Error: --case-index must be between 0 and {len(cases) - 1}")
            return
        indices = [args.case_index]

    with httpx.Client() as client:
        for index in indices:
            case = cases[index]
            try:
                prices = process_case(case, client)
            except SteamBlocked as e:
                prices = e.args[1] if len(e.args) > 1 else {}
                # Shown as a warning annotation on the GitHub Actions run.
                print(f"::warning::Steam is rate limiting '{case['name']}' ({e.args[0]}); "
                      f"stopped early with {len(prices)} prices. "
                      f"Items not fetched keep their previous price.")

            if not prices:
                print(f"  No prices fetched for {case['name']}, skipping output file")
                continue

            output_path = DATA_DIR / f"prices_case_{index}.json"
            output_path.write_text(json.dumps(prices, indent=2))
            print(f"\n  Written {len(prices)} entries to {output_path.name}")


if __name__ == "__main__":
    main()
