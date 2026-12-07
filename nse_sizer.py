#!/usr/bin/env python3
"""
NSE Position Sizer — Indian market
Calculates shares, rupee risk, and all Indian charges:
STT, NSE transaction charges, SEBI fee, stamp duty, GST
"""
import argparse
import json
import math
import os
import sys

CONFIG_PATH = os.path.expanduser("~/nse_trading/trader/config.json")

def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)

def calculate_charges(entry, shares, cfg):
    charges = cfg.get("charges_inr", {})
    buy_value = entry * shares
    sell_value = entry * shares

    brokerage    = charges.get("brokerage_flat", 20) * 2
    stt          = sell_value * charges.get("stt_sell_pct", 0.025) / 100
    exchange_txn = (buy_value + sell_value) * charges.get("exchange_txn_pct", 0.00335) / 100
    sebi_fee     = (buy_value + sell_value) * charges.get("sebi_pct", 0.0001) / 100
    stamp_duty   = buy_value * charges.get("stamp_buy_pct", 0.015) / 100
    gst_rate     = charges.get("gst_pct", 18) / 100
    gst          = (brokerage + exchange_txn + sebi_fee) * gst_rate

    total = brokerage + stt + exchange_txn + sebi_fee + stamp_duty + gst
    return {
        "brokerage": brokerage,
        "stt": stt,
        "exchange_txn": exchange_txn,
        "sebi_fee": sebi_fee,
        "stamp_duty": stamp_duty,
        "gst": gst,
        "total": total,
    }

def nse_tick(price):
    """NSE tick sizes (from April 2025)"""
    if price <= 250:    return 0.01
    if price <= 1000:   return 0.05
    if price <= 5000:   return 0.10
    if price <= 10000:  return 0.50
    if price <= 20000:  return 1.00
    return 5.00

def round_to_tick(price, direction="down"):
    tick = nse_tick(price)
    if direction == "down":
        return round(math.floor(price / tick + 1e-9) * tick, 2)
    return round(math.ceil(price / tick - 1e-9) * tick, 2)

def size(entry, stop, target=None):
    cfg = load_config()
    capital     = cfg.get("capital_inr", 200000)
    max_loss    = cfg.get("max_loss_per_trade_inr", 2000)
    max_pos_pct = cfg.get("max_position_pct", 100) / 100

    risk_per_share = entry - stop
    if risk_per_share <= 0:
        print("Stop must be below entry price")
        sys.exit(1)

    shares_by_risk    = int(max_loss / risk_per_share)
    shares_by_capital = int((capital * max_pos_pct) / entry)
    shares = min(shares_by_risk, shares_by_capital)

    if shares <= 0:
        print("Position too small — check entry/stop gap")
        sys.exit(1)

    charges = calculate_charges(entry, shares, cfg)
    total_risk = (risk_per_share * shares) + charges["total"]

    tick = nse_tick(entry)
    stop_rounded   = round_to_tick(stop, "down")
    target_rounded = round_to_tick(target if target is not None else (entry + 2 * risk_per_share), "up")

    print(f"\n{'='*55}")
    print("  NSE POSITION SIZER")
    print(f"{'='*55}")
    print(f"  Entry:        ₹{entry:.2f}")
    print(f"  Stop:         ₹{stop_rounded:.2f} (NSE tick: ₹{tick})")
    print(f"  Target (2R):  ₹{target_rounded:.2f}")
    print(f"  Risk/share:   ₹{risk_per_share:.2f}")
    print(f"  Shares:       {shares} (risk: {shares_by_risk}, capital: {shares_by_capital})")
    print(f"  Trade value:  ₹{entry * shares:,.2f}")
    print("\n  CHARGES:")
    print(f"    Brokerage:  ₹{charges['brokerage']:.2f}")
    print(f"    STT:        ₹{charges['stt']:.2f}")
    print(f"    Exchange:   ₹{charges['exchange_txn']:.2f}")
    print(f"    SEBI:       ₹{charges['sebi_fee']:.2f}")
    print(f"    Stamp duty: ₹{charges['stamp_duty']:.2f}")
    print(f"    GST:        ₹{charges['gst']:.2f}")
    print(f"    TOTAL:      ₹{charges['total']:.2f}")
    print(f"\n  Max risk (incl. charges): ₹{total_risk:.2f}")
    print(f"  Budget limit:             ₹{max_loss:.2f}")
    status = "WITHIN LIMIT" if total_risk <= max_loss * 1.1 else "OVER LIMIT"
    print(f"  Status: {status}")
    print(f"{'='*55}\n")

if __name__ == "__main__":
    p = argparse.ArgumentParser(description="NSE Position Sizer")
    p.add_argument("--entry", type=float, required=True)
    p.add_argument("--stop",  type=float, required=True)
    p.add_argument("--target",type=float)
    args = p.parse_args()
    size(args.entry, args.stop, args.target)
