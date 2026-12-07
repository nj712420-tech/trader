#!/usr/bin/env python3
"""
NSE Universe Builder
Downloads Nifty 500 constituent list and creates universe.txt
with Yahoo Finance compatible .NS tickers
"""
import argparse
import csv
import io
import os
import sys
import urllib.request

UNIVERSE_PATH = os.path.expanduser("~/nse_trading/trader/universe.txt")

NIFTY_URLS = {
    "nifty500": [
        "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
        "https://www.niftyindices.com/IndexConstituents/ind_nifty500list.csv",
    ],
    "nifty100": [
        "https://archives.nseindia.com/content/indices/ind_nifty100list.csv",
        "https://www.niftyindices.com/IndexConstituents/ind_nifty100list.csv",
    ],
    "nifty50": [
        "https://archives.nseindia.com/content/indices/ind_nifty50list.csv",
        "https://www.niftyindices.com/IndexConstituents/ind_nifty50list.csv",
    ],
}

def fetch_from_nse(index="nifty500"):
    urls = NIFTY_URLS.get(index, NIFTY_URLS["nifty500"])
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/csv,text/plain,*/*",
    }
    for url in urls:
        print(f"Fetching {index} from: {url}")
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = r.read().decode("utf-8-sig")
            tickers = parse_csv(data)
            if tickers:
                print(f"Fetched {len(tickers)} tickers from {url}")
                return tickers
            print(f"Empty CSV parsed from {url}, trying next...")
        except Exception as e:
            print(f"Fetch failed for {url}: {e}")
    print("Try: python3 nse_universe.py --file ind_nifty500list.csv")
    return []

def parse_csv(data):
    tickers = []
    reader = csv.DictReader(io.StringIO(data))
    for row in reader:
        sym = (row.get("Symbol") or row.get("symbol") or "").strip()
        series = (row.get("Series") or row.get("series") or "EQ").strip()
        if sym and series == "EQ":
            tickers.append(sym + ".NS")
    return tickers

def load_from_file(filepath):
    print(f"Loading from file: {filepath}")
    with open(filepath, encoding="utf-8-sig") as f:
        data = f.read()
    tickers = parse_csv(data)
    print(f"Loaded {len(tickers)} tickers from file")
    return tickers

def save(tickers):
    os.makedirs(os.path.dirname(UNIVERSE_PATH), exist_ok=True)
    unique = sorted(set(tickers))
    with open(UNIVERSE_PATH, "w", encoding="utf-8") as f:
        for t in unique:
            f.write(t + "\n")
    print(f"Saved {len(unique)} tickers to {UNIVERSE_PATH}")

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--index", default="nifty500", choices=["nifty50", "nifty100", "nifty500"])
    p.add_argument("--file", help="Local CSV file from niftyindices.com")
    args = p.parse_args()

    if args.file:
        tickers = load_from_file(args.file)
    else:
        tickers = fetch_from_nse(args.index)

    if tickers:
        save(tickers)
    else:
        print("No tickers fetched. Download CSV manually:")
        print("  https://www.niftyindices.com/IndexConstituents/ind_nifty500list.csv")
        sys.exit(1)
