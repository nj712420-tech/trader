#!/usr/bin/env python3
"""
NSE News Fetcher — Indian market news
Sources: Economic Times RSS + Mint RSS + NSE announcements (when accessible) + Yahoo Finance
"""
import datetime
import http.cookiejar
import json
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

IST_OFFSET = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

NSE_HOME = "https://www.nseindia.com"
NSE_CORP_FEED = "https://www.nseindia.com/api/corporate-announcements?index=equities"
ET_RSS = "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms"
MINT_RSS = "https://www.livemint.com/rss/markets"

def fetch_rss_headlines(url, source_name, limit=5):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            root = ET.fromstring(r.read())
        items = root.findall(".//item")[:limit]
        return [
            {
                "title": item.findtext("title", "").strip(),
                "link": item.findtext("link", "").strip(),
                "source": source_name,
            }
            for item in items
        ]
    except Exception as e:
        return [{"title": f"{source_name} feed error: {e}", "source": source_name}]

def fetch_yahoo_news(ticker):
    """ticker should be RELIANCE.NS format"""
    url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={urllib.parse.quote(ticker)}&region=IN&lang=en-IN"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "day-trader-skill/2.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            root = ET.fromstring(r.read())
        items = root.findall(".//item")[:3]
        if items:
            return [
                {"title": i.findtext("title", "").strip(), "source": "Yahoo Finance"}
                for i in items
            ]
    except Exception:
        pass
    url2 = f"https://query1.finance.yahoo.com/v1/finance/search?q={urllib.parse.quote(ticker)}&newsCount=3"
    try:
        req = urllib.request.Request(url2, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
        news = data.get("news", [])[:3]
        if news:
            return [
                {"title": n.get("title", ""), "source": n.get("publisher", "Yahoo")}
                for n in news
            ]
    except Exception as e:
        return [{"title": f"Yahoo error for {ticker}: {e}", "source": "Yahoo"}]
    return [{"title": "No recent Yahoo headlines", "source": "Yahoo"}]

def fetch_nse_announcements():
    try:
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/json,text/html,*/*",
            "Accept-Language": "en-US,en;q=0.9",
        }
        opener.open(urllib.request.Request(NSE_HOME, headers=headers), timeout=10).read()
        req = urllib.request.Request(NSE_CORP_FEED, headers={**headers, "Referer": NSE_HOME + "/companies-listing/corporate-filings-announcements"})
        with opener.open(req, timeout=10) as r:
            data = json.loads(r.read())
        announcements = data[:10] if isinstance(data, list) else []
        return [{"symbol": a.get("symbol", ""), "subject": a.get("desc", "") or a.get("subject", "")} for a in announcements]
    except Exception as e:
        return [{"symbol": "NSE", "subject": f"NSE feed unavailable ({e}) — check ET/Mint/Yahoo below"}]

def main():
    now = datetime.datetime.now(IST_OFFSET)
    print(f"\n{'='*60}")
    print(f"  NSE MARKET NEWS — {now.strftime('%d %b %Y %H:%M IST')}")
    print(f"{'='*60}\n")

    print("ECONOMIC TIMES TOP HEADLINES:")
    for h in fetch_rss_headlines(ET_RSS, "Economic Times"):
        print(f"  * {h['title']}")

    print("\nLIVEMINT MARKETS HEADLINES:")
    for h in fetch_rss_headlines(MINT_RSS, "Livemint"):
        print(f"  * {h['title']}")

    print(f"\nNSE CORPORATE ANNOUNCEMENTS (Latest 10):")
    for a in fetch_nse_announcements():
        print(f"  * [{a.get('symbol', '')}] {a.get('subject', '')}")

    top_stocks = ["RELIANCE.NS", "TCS.NS", "INFY.NS", "HDFCBANK.NS", "ICICIBANK.NS"]
    if len(sys.argv) > 1:
        top_stocks = [s if (s.endswith(".NS") or s.endswith(".BO")) else s + ".NS" for s in sys.argv[1:]]

    print(f"\nSTOCK-SPECIFIC NEWS:")
    for ticker in top_stocks:
        news = fetch_yahoo_news(ticker)
        if news:
            print(f"\n  {ticker}:")
            for n in news:
                print(f"    * {n['title']} [{n['source']}]")

    print(f"\n{'='*60}\n")

if __name__ == "__main__":
    main()
