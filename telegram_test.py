#!/usr/bin/env python3
"""Test Telegram bot connectivity"""
import json
import os
import sys
import urllib.request

cfg_path = os.path.expanduser("~/nse_trading/trader/config.json")
with open(cfg_path, encoding="utf-8") as f:
    cfg = json.load(f)

token   = cfg.get("notify", {}).get("telegram_bot_token", "")
chat_id = cfg.get("notify", {}).get("telegram_chat_id", "")

if not token or not chat_id:
    print("Token or chat_id missing in config.json")
    print("  Set them first in ~/nse_trading/trader/config.json under notify:")
    print('  "telegram_bot_token": "7xxx:AAH...", "telegram_chat_id": "123456789"')
    sys.exit(1)

msg = "NSE Trader Alerts test — phone alerts work!"
url = f"https://api.telegram.org/bot{token}/sendMessage"
data = json.dumps({"chat_id": chat_id, "text": msg}).encode()
req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
try:
    with urllib.request.urlopen(req, timeout=10) as r:
        resp = json.loads(r.read())
    if resp.get("ok"):
        print("Telegram test PASSED — check your phone!")
    else:
        print(f"Telegram error: {resp}")
except Exception as e:
    print(f"Request failed: {e}")
