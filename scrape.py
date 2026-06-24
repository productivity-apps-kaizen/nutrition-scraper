"""
MyNetDiary nutrition scraper → MongoDB

Uses the muiGetDashboard.do API (discovered via browser inspection).

Usage:
  python scrape.py                        # last 30 days
  python scrape.py --days 90             # last 90 days
  python scrape.py --start-date 2020-01-01  # from a specific date to today
  python scrape.py --all                 # all history from 2015-01-01
  python scrape.py --test                # fetch yesterday only to verify cookie

.env variables:
  MONGODB_URI       MongoDB connection string
  MONGODB_DB        Database name (default: health)
  MND_COOKIE        Your session cookie value from mynetdiary.com DevTools
  MND_COOKIE_NAME   Cookie name (default: JSESSIONID)
"""

import argparse
import os
import sys
import time
from datetime import date, datetime, timedelta

import browser_cookie3
import requests
from dotenv import load_dotenv
from pymongo import MongoClient, UpdateOne

load_dotenv()

MONGODB_URI = os.environ.get("MONGODB_URI")
MONGODB_DB = os.environ.get("MONGODB_DB", "health")
COLLECTION = "nutrition"

MND_COOKIE = os.environ.get("MND_COOKIE")
MND_COOKIE_NAME = os.environ.get("MND_COOKIE_NAME", "JSESSIONID")

API_URL = "https://www.mynetdiary.com/muiGetDashboard.do"

# MyNetDiary internal nutrient numbers
NUTR_PROTEIN = 203
NUTR_FAT = 204
NUTR_CARBS = 205


# ---------------------------------------------------------------------------
# Session helpers
# ---------------------------------------------------------------------------

def get_cookie_from_chrome() -> str:
    """Read the MyNetDiary session cookie straight from Chrome's cookie store."""
    try:
        jar = browser_cookie3.chrome(domain_name="mynetdiary.com")
        for cookie in jar:
            if cookie.name == MND_COOKIE_NAME and len(cookie.value) >= 16:
                print(f"  [browser-cookie3] found {cookie.name} in Chrome", file=sys.stderr)
                return cookie.value
    except Exception as e:
        print(f"  [browser-cookie3] {e}", file=sys.stderr)
    return ""


def make_session() -> requests.Session:
    cookie_value = MND_COOKIE or get_cookie_from_chrome()
    if not cookie_value:
        print(
            "No session cookie found. Log into mynetdiary.com in Chrome and try again.",
            file=sys.stderr,
        )
        sys.exit(1)

    source = ".env" if MND_COOKIE else "Chrome"
    print(f"  Using cookie from {source}")

    s = requests.Session()
    s.cookies.set(MND_COOKIE_NAME, cookie_value, domain="www.mynetdiary.com")
    s.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/javascript, */*",
        "Referer": "https://www.mynetdiary.com/dashboard.do",
    })
    return s


# ---------------------------------------------------------------------------
# API fetching
# ---------------------------------------------------------------------------

def fetch_day(session: requests.Session, day: date) -> dict | None:
    """Fetch raw API response for a single day. Returns None on auth failure."""
    params = {"date": day.strftime("%Y-%m-%d"), "return": "session"}
    resp = session.get(API_URL, params=params, timeout=30)

    if resp.status_code != 200:
        print(f"  HTTP {resp.status_code}", file=sys.stderr)
        return None

    if "logon" in resp.url.lower():
        print(
            "\nSession expired — copy a fresh cookie from DevTools and update MND_COOKIE in .env",
            file=sys.stderr,
        )
        sys.exit(1)

    try:
        payload = resp.json()
    except Exception:
        print(f"  bad JSON (len={len(resp.text)})", file=sys.stderr)
        return None

    if payload.get("needLogon"):
        print(
            "\nSession expired — copy a fresh JSESSIONID cookie from DevTools and update MND_COOKIE in .env",
            file=sys.stderr,
        )
        sys.exit(1)

    return payload


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------

def _parse_label(label: str) -> float:
    """Turn '1,234.5 g' or '1234' into a float."""
    try:
        return float(label.replace(",", "").replace("g", "").strip())
    except (ValueError, AttributeError):
        return 0.0


def parse_day(raw: dict, day: date) -> dict | None:
    """Extract a clean nutrition document from the raw API payload."""
    data = raw.get("data", {})
    day_totals = data.get("dayTotals", {})
    eaten = day_totals.get("eaten", {})

    try:
        calories_kcal = float(str(eaten.get("value", "0")).replace(",", ""))
    except (ValueError, TypeError):
        calories_kcal = 0.0

    protein_g = fat_g = carbs_g = 0.0
    nutrients_raw = data.get("dayNutrientsData", {}).get("nutrientsCarbFatProt", [])
    for nutr in nutrients_raw:
        try:
            nutr_no = int(nutr.get("nutrNo", -1))
            label = nutr.get("dailyProgressView", {}).get("consumedLbl", "0")
            value = _parse_label(label)
            if nutr_no == NUTR_PROTEIN:
                protein_g = value
            elif nutr_no == NUTR_FAT:
                fat_g = value
            elif nutr_no == NUTR_CARBS:
                carbs_g = value
        except (KeyError, ValueError, TypeError):
            continue

    return {
        "date": day.strftime("%Y-%m-%d"),
        "calories_kcal": calories_kcal,
        "protein_g": protein_g,
        "fat_g": fat_g,
        "carbs_g": carbs_g,
        "scraped_at": datetime.utcnow(),
        "_raw": raw,
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="MyNetDiary → MongoDB scraper")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--days", type=int, default=30, help="Days back to scrape (default: 30)")
    group.add_argument("--start-date", metavar="YYYY-MM-DD", help="Scrape from this date to today")
    group.add_argument("--all", action="store_true", help="Scrape all history from 2015-01-01")
    parser.add_argument("--test", action="store_true", help="Fetch yesterday only to verify cookie")
    args = parser.parse_args()

    print("MyNetDiary → MongoDB scraper")

    if not MND_COOKIE:
        print("Set MND_COOKIE in .env", file=sys.stderr)

    session = make_session()
    today = date.today()

    if args.test:
        yesterday = today - timedelta(days=1)
        print(f"Testing with {yesterday}...")
        raw = fetch_day(session, yesterday)
        if not raw:
            print("No response — cookie may be wrong.")
            sys.exit(1)
        doc = parse_day(raw, yesterday)
        if doc and doc["calories_kcal"]:
            print(f"OK: {doc}")
        else:
            print("Got a response but couldn't parse nutrition. Raw dayTotals:")
            print(raw.get("data", {}).get("dayTotals"))
        sys.exit(0)

    # Determine date range
    if args.all:
        start = date(2015, 1, 1)
    elif args.start_date:
        start = datetime.strptime(args.start_date, "%Y-%m-%d").date()
    else:
        start = today - timedelta(days=args.days)

    if not MONGODB_URI:
        print("Set MONGODB_URI in .env", file=sys.stderr)
        sys.exit(1)

    print("Connecting to MongoDB...")
    client = MongoClient(MONGODB_URI)
    col = client[MONGODB_DB][COLLECTION]
    col.create_index("date", unique=True)

    # Build list of dates that need scraping
    dates_to_fetch: list[date] = []
    current = start
    while current <= today:
        dates_to_fetch.append(current)
        current += timedelta(days=1)

    total = len(dates_to_fetch)
    print(f"  {start} → {today}  ({total} days)\n")

    ops: list[UpdateOne] = []
    inserted = updated = 0

    for i, day in enumerate(dates_to_fetch):
        date_str = day.strftime("%Y-%m-%d")

        if col.find_one({"date": date_str}):
            continue

        raw = fetch_day(session, day)
        if raw is None:
            print(f"  {date_str} ... no data")
            time.sleep(0.4)
            continue

        doc = parse_day(raw, day)
        if doc:
            ops.append(UpdateOne({"date": date_str}, {"$set": doc}, upsert=True))
            cal = doc.get("calories_kcal", 0)
            p = doc.get("protein_g") or "?"
            c = doc.get("carbs_g") or "?"
            f = doc.get("fat_g") or "?"
            print(f"  {date_str}  cal={cal:.0f}  P={p}g  C={c}g  F={f}g")
        else:
            print(f"  {date_str} ... no data")

        # Flush in batches of 50
        if len(ops) >= 50:
            result = col.bulk_write(ops)
            inserted += result.upserted_count
            updated += result.modified_count
            ops = []

        time.sleep(0.4)

    if ops:
        result = col.bulk_write(ops)
        inserted += result.upserted_count
        updated += result.modified_count

    client.close()

    if inserted + updated:
        print(f"\nDone: {inserted} inserted, {updated} updated → {MONGODB_DB}.{COLLECTION}.")
    else:
        print("\nNo data written. Run with --test to debug.")


if __name__ == "__main__":
    main()
