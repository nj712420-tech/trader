#!/usr/bin/env python3
"""
NSE Stock Analyzer
Runs trader-entry via nse_bridge.py with NSE (.NS) tickers and IST hours
"""
import os
import subprocess
import sys
import time

WORKSPACE = os.path.expanduser("~/nse_trading")
BRIDGE = os.path.join(WORKSPACE, "patches", "nse_bridge.py")

NSE_STOCKS = [
    "RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK",
    "HINDUNILVR", "ITC", "SBIN", "BAJFINANCE", "WIPRO",
    "TATAMOTORS", "AXISBANK", "MARUTI", "NESTLEIND", "TITAN",
]

def run(cmd, label=""):
    print(f"\n{'─'*50}", flush=True)
    print(f"  {label}", flush=True)
    print(f"{'─'*50}", flush=True)
    r = subprocess.run(cmd, cwd=WORKSPACE, capture_output=False, text=True)
    return r.returncode

def main():
    stocks = sys.argv[1:] if len(sys.argv) > 1 else NSE_STOCKS
    for stock in stocks:
        ticker_ns = stock if stock.endswith((".NS", ".BO")) else stock + ".NS"
        ticker_plain = stock.replace(".NS", "").replace(".BO", "")
        run(["python3", BRIDGE, "entry", "check", ticker_ns], f"ENTRY CHECK: {ticker_plain}")
        time.sleep(1)
    print("\nAnalysis complete", flush=True)

if __name__ == "__main__":
    main()
