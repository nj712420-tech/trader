#!/usr/bin/env python3
"""
NSE Paper Trading System — Standalone + Workspace-Integrated Runner
===================================================================
All-in-one paper trading runner for NSE equities (`.NS` / `.BO` on Yahoo Finance)
with Asia/Kolkata (IST) market hours, SQLite persistence (`paper_trades.db`),
NSE tick-size rounding, Indian buy/sell charges (brokerage, STT, exchange txn,
SEBI fee, stamp duty, GST), daily loss guard, live exit monitoring, and
interactive/CLI modes.

Strictly paper trading only — never connects to a live broker or places orders.
"""

import argparse
import datetime
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zoneinfo

IST = zoneinfo.ZoneInfo("Asia/Kolkata")
EPOCH_UTC = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)

WORKSPACE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(WORKSPACE, "trader", "config.json")
DB_PATH = os.path.join(WORKSPACE, "paper_trades.db")
LOG_DIR = os.path.join(WORKSPACE, "logs")
LOG_PATH = os.path.join(LOG_DIR, "paper_trader.log")
UNIVERSE_PATH = os.path.join(WORKSPACE, "trader", "universe.txt")
BRIDGE_PATH = os.path.join(WORKSPACE, "patches", "nse_bridge.py")

UA = "Mozilla/5.0 (compatible; nse-paper-trader/2.0; +https://github.com/Jakeschincariol/day-trader-skill)"
HOSTS = ("query2", "query1")

NSE_HOLIDAYS_2026 = {
    datetime.date(2026, 1, 26),   # Republic Day
    datetime.date(2026, 3, 25),   # Holi
    datetime.date(2026, 4, 2),    # Ram Navami
    datetime.date(2026, 4, 10),   # Good Friday
    datetime.date(2026, 4, 14),   # Dr. Ambedkar Jayanti
    datetime.date(2026, 5, 1),    # Maharashtra Day
    datetime.date(2026, 8, 15),   # Independence Day
    datetime.date(2026, 10, 2),   # Gandhi Jayanti
    datetime.date(2026, 10, 22),  # Diwali (Laxmi Pujan)
    datetime.date(2026, 11, 5),   # Diwali Balipratipada
    datetime.date(2026, 12, 25),  # Christmas
}

MARKET_OPEN = datetime.time(9, 15)
MARKET_CLOSE = datetime.time(15, 30)

DEFAULT_CONFIG = {
    "capital_inr": 200000.0,
    "max_loss_per_trade_inr": 2000.0,
    "max_daily_loss_inr": 4000.0,
    "max_position_pct": 100.0,
    "no_entries_after": "15:00",
    "flat_by": "15:10",
    "market": "NSE",
    "currency": "INR",
    "charges_inr": {
        "brokerage_flat": 20.0,
        "stt_sell_pct": 0.025,
        "exchange_txn_pct": 0.00335,
        "sebi_pct": 0.0001,
        "stamp_buy_pct": 0.015,
        "gst_pct": 18.0,
    },
    "notify": {
        "telegram_bot_token": "",
        "telegram_chat_id": "",
    },
}


class PaperTraderError(Exception):
    """Domain error with user-friendly message."""


# ---------------------------------------------------------------------------
# Logging, Config, and Notifications
# ---------------------------------------------------------------------------

def now_ist():
    """Current timezone-aware datetime in Asia/Kolkata (IST)."""
    return datetime.datetime.now(IST)


def log_event(message):
    """Append a timestamped IST log line to logs/paper_trader.log silently."""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        ts = now_ist().strftime("%Y-%m-%d %H:%M:%S IST")
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {message}\n")
    except OSError:
        pass


def load_config(path=CONFIG_PATH):
    """Read config.json cleanly without modifying it; supply safe defaults for missing keys."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError) as exc:
            raise PaperTraderError(f"Failed to read config at {path}: {exc}")
        if isinstance(raw, dict):
            for key, val in raw.items():
                if key in ("charges_inr", "notify") and isinstance(val, dict):
                    merged = dict(cfg.get(key, {}))
                    merged.update(val)
                    cfg[key] = merged
                elif val is not None:
                    cfg[key] = val
    # Ensure optional keys default cleanly
    if not cfg.get("max_position_pct"):
        cfg["max_position_pct"] = 100.0
    if not cfg.get("no_entries_after"):
        cfg["no_entries_after"] = "15:00"
    if not cfg.get("flat_by"):
        cfg["flat_by"] = "15:10"
    return cfg


def parse_hhmm(value, fallback):
    """Parse HH:MM string into datetime.time."""
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(value or ""))
    if not m:
        return fallback
    h, mi = int(m.group(1)), int(m.group(2))
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return fallback
    return datetime.time(h, mi)


def send_telegram(cfg, text):
    """Send Telegram alert if bot token and chat_id are configured; no-op otherwise."""
    notify = cfg.get("notify") or {}
    token = str(notify.get("telegram_bot_token") or "").strip()
    chat_id = str(notify.get("telegram_chat_id") or "").strip()
    if not token or not chat_id:
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
        return bool(body.get("ok"))
    except Exception as exc:
        log_event(f"Telegram notify failed: {exc}")
        return False


# ---------------------------------------------------------------------------
# NSE Market Clock & Tick Rules
# ---------------------------------------------------------------------------

def market_status(cfg, dt=None):
    """Evaluate NSE market open/closed state, entry cutoff, and square-off status in IST."""
    now = dt or now_ist()
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    else:
        now = now.astimezone(IST)
    today = now.date()
    cur_t = now.time()

    cutoff_str = str(cfg.get("no_entries_after") or "15:00")
    flat_by_str = str(cfg.get("flat_by") or "15:10")
    cutoff_t = parse_hhmm(cutoff_str, datetime.time(15, 0))
    flat_by_t = parse_hhmm(flat_by_str, datetime.time(15, 10))

    if today.weekday() >= 5:
        return {
            "open": False,
            "phase": "WEEKEND",
            "now": now,
            "today": today.isoformat(),
            "reason": f"NSE CLOSED — {now.strftime('%A %d %b %Y %H:%M IST')} (Weekend)",
            "can_enter": False,
            "past_cutoff": True,
            "past_flat_by": False,
            "no_entries_after": cutoff_str,
            "flat_by": flat_by_str,
        }
    if today in NSE_HOLIDAYS_2026:
        return {
            "open": False,
            "phase": "HOLIDAY",
            "now": now,
            "today": today.isoformat(),
            "reason": f"NSE CLOSED — {now.strftime('%A %d %b %Y %H:%M IST')} (Market Holiday)",
            "can_enter": False,
            "past_cutoff": True,
            "past_flat_by": False,
            "no_entries_after": cutoff_str,
            "flat_by": flat_by_str,
        }
    if cur_t < MARKET_OPEN:
        opens_at = datetime.datetime.combine(today, MARKET_OPEN, tzinfo=IST)
        mins = int((opens_at - now).total_seconds() // 60)
        return {
            "open": False,
            "phase": "PRE_OPEN",
            "now": now,
            "today": today.isoformat(),
            "reason": f"NSE CLOSED — {now.strftime('%H:%M IST')} — Opens in {mins} min at 09:15 IST",
            "can_enter": False,
            "past_cutoff": False,
            "past_flat_by": False,
            "no_entries_after": cutoff_str,
            "flat_by": flat_by_str,
        }
    if cur_t >= MARKET_CLOSE:
        return {
            "open": False,
            "phase": "AFTER_CLOSE",
            "now": now,
            "today": today.isoformat(),
            "reason": f"NSE CLOSED — {now.strftime('%H:%M IST')} — Market closed at 15:30 IST",
            "can_enter": False,
            "past_cutoff": True,
            "past_flat_by": True,
            "no_entries_after": cutoff_str,
            "flat_by": flat_by_str,
        }

    closes_at = datetime.datetime.combine(today, MARKET_CLOSE, tzinfo=IST)
    mins_left = int((closes_at - now).total_seconds() // 60)
    past_cutoff = cur_t >= cutoff_t
    past_flat_by = cur_t >= flat_by_t
    return {
        "open": True,
        "phase": "OPEN",
        "now": now,
        "today": today.isoformat(),
        "reason": f"NSE OPEN — {now.strftime('%H:%M IST')} — Closes in {mins_left} min at 15:30 IST",
        "can_enter": not past_cutoff,
        "past_cutoff": past_cutoff,
        "past_flat_by": past_flat_by,
        "no_entries_after": cutoff_str,
        "flat_by": flat_by_str,
    }


def nse_tick(price):
    """NSE cash equity tick size ladder (post April 2025 revision)."""
    if price <= 250:
        return 0.01
    if price <= 1000:
        return 0.05
    if price <= 5000:
        return 0.10
    if price <= 10000:
        return 0.50
    if price <= 20000:
        return 1.00
    return 5.00


def round_to_tick(price, direction="nearest"):
    """Round price cleanly to the valid NSE tick size."""
    tick = nse_tick(price)
    if direction == "down":
        val = math.floor(price / tick + 1e-9) * tick
    elif direction == "up":
        val = math.ceil(price / tick - 1e-9) * tick
    else:
        val = round(price / tick) * tick
    return round(val, 2)


# ---------------------------------------------------------------------------
# Indian Brokerage & Statutory Charges
# ---------------------------------------------------------------------------

def calculate_leg_charges(turnover, side, cfg):
    """Calculate single-leg charges (BUY or SELL) for Indian equity intraday."""
    c = cfg.get("charges_inr") or {}
    brokerage = float(c.get("brokerage_flat", 20.0))
    exchange_txn = turnover * float(c.get("exchange_txn_pct", 0.00335)) / 100.0
    sebi_fee = turnover * float(c.get("sebi_pct", 0.0001)) / 100.0
    gst_rate = float(c.get("gst_pct", 18.0)) / 100.0

    if side.upper() == "BUY":
        stt = 0.0
        stamp_duty = turnover * float(c.get("stamp_buy_pct", 0.015)) / 100.0
    else:
        stt = turnover * float(c.get("stt_sell_pct", 0.025)) / 100.0
        stamp_duty = 0.0

    gst = (brokerage + exchange_txn + sebi_fee) * gst_rate
    total = brokerage + stt + exchange_txn + sebi_fee + stamp_duty + gst
    return {
        "brokerage": round(brokerage, 4),
        "stt": round(stt, 4),
        "exchange_txn": round(exchange_txn, 4),
        "sebi_fee": round(sebi_fee, 4),
        "stamp_duty": round(stamp_duty, 4),
        "gst": round(gst, 4),
        "total": round(total, 2),
    }


def calculate_round_trip_charges(entry_price, exit_price, qty, cfg):
    """Calculate exact buy-side + sell-side charges and combined breakdown."""
    buy_val = entry_price * qty
    sell_val = exit_price * qty
    buy_leg = calculate_leg_charges(buy_val, "BUY", cfg)
    sell_leg = calculate_leg_charges(sell_val, "SELL", cfg)
    return {
        "buy": buy_leg,
        "sell": sell_leg,
        "brokerage": round(buy_leg["brokerage"] + sell_leg["brokerage"], 2),
        "stt": round(buy_leg["stt"] + sell_leg["stt"], 2),
        "exchange_txn": round(buy_leg["exchange_txn"] + sell_leg["exchange_txn"], 2),
        "sebi_fee": round(buy_leg["sebi_fee"] + sell_leg["sebi_fee"], 2),
        "stamp_duty": round(buy_leg["stamp_duty"] + sell_leg["stamp_duty"], 2),
        "gst": round(buy_leg["gst"] + sell_leg["gst"], 2),
        "buy_charges": round(buy_leg["total"], 2),
        "sell_charges": round(sell_leg["total"], 2),
        "total": round(buy_leg["total"] + sell_leg["total"], 2),
    }


# ---------------------------------------------------------------------------
# Position Sizing & Risk Checks
# ---------------------------------------------------------------------------

def size_trade(entry, stop, target, cfg, custom_qty=None):
    """Size a long NSE equity position using capital_inr, max_loss_per_trade_inr, and max_position_pct."""
    capital = float(cfg.get("capital_inr", 200000.0))
    max_loss = float(cfg.get("max_loss_per_trade_inr", 2000.0))
    max_pos_pct = float(cfg.get("max_position_pct", 100.0)) / 100.0

    entry_r = round_to_tick(entry, "nearest")
    stop_r = round_to_tick(stop, "down")
    risk_per_share = round(entry_r - stop_r, 2)
    if risk_per_share <= 0:
        raise PaperTraderError(f"Stop price (₹{stop_r:.2f}) must be strictly below entry price (₹{entry_r:.2f}).")

    if target is None:
        target_r = round_to_tick(entry_r + 2.0 * risk_per_share, "up")
    else:
        target_r = round_to_tick(target, "up")
    if target_r <= entry_r:
        raise PaperTraderError(f"Target price (₹{target_r:.2f}) must be strictly above entry price (₹{entry_r:.2f}).")

    shares_by_risk = int(max_loss // risk_per_share)
    shares_by_capital = int((capital * max_pos_pct) // entry_r)
    qty = custom_qty if custom_qty is not None else min(shares_by_risk, shares_by_capital)
    if qty <= 0:
        raise PaperTraderError(
            f"Calculated quantity is 0 shares (risk/share ₹{risk_per_share:.2f}, "
            f"max loss ₹{max_loss:.2f}, max position ₹{capital * max_pos_pct:,.2f})."
        )

    charges_at_stop = calculate_round_trip_charges(entry_r, stop_r, qty, cfg)
    charges_at_entry = calculate_round_trip_charges(entry_r, entry_r, qty, cfg)
    est_risk_inr = round(risk_per_share * qty + charges_at_stop["total"], 2)

    return {
        "entry": entry_r,
        "stop": stop_r,
        "target": target_r,
        "tick": nse_tick(entry_r),
        "risk_per_share": risk_per_share,
        "shares_by_risk": shares_by_risk,
        "shares_by_capital": shares_by_capital,
        "qty": qty,
        "trade_value": round(entry_r * qty, 2),
        "buy_charges": charges_at_entry["buy_charges"],
        "est_sell_charges": charges_at_entry["sell_charges"],
        "est_total_charges": charges_at_entry["total"],
        "charges_breakdown": charges_at_entry,
        "risk_inr": est_risk_inr,
    }


# ---------------------------------------------------------------------------
# SQLite Persistence (paper_trades.db)
# ---------------------------------------------------------------------------

def get_db(db_path=DB_PATH):
    """Open SQLite database and ensure the trades table exists."""
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL DEFAULT 'BUY',
            qty INTEGER NOT NULL,
            entry_price REAL NOT NULL,
            stop_price REAL NOT NULL,
            target_price REAL NOT NULL,
            exit_price REAL,
            status TEXT NOT NULL DEFAULT 'OPEN',
            exit_reason TEXT,
            buy_charges REAL NOT NULL DEFAULT 0.0,
            sell_charges REAL NOT NULL DEFAULT 0.0,
            total_charges REAL NOT NULL DEFAULT 0.0,
            gross_pnl REAL,
            net_pnl REAL,
            risk_inr REAL NOT NULL DEFAULT 0.0,
            opened_at TEXT NOT NULL,
            closed_at TEXT,
            trade_date TEXT NOT NULL,
            notes TEXT
        )
        """
    )
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(trades)").fetchall()}
    for col, col_type in (
        ("idea_entry_low", "REAL"),
        ("idea_entry_high", "REAL"),
        ("idea_entry_mid", "REAL"),
        ("idea_stop_price", "REAL"),
        ("idea_target_price", "REAL"),
        ("idea_qty", "INTEGER"),
        ("idea_expected_profit", "REAL"),
        ("idea_expected_loss", "REAL"),
        ("idea_source", "TEXT"),
        ("stop_mode", "TEXT"),
        ("fill_source", "TEXT"),
        ("slippage_inr", "REAL"),
    ):
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE trades ADD COLUMN {col} {col_type}")
    conn.commit()
    return conn


def daily_loss_status(conn, today_str, cfg):
    """Compute today's realized loss, open risk, and remaining daily risk budget."""
    max_daily = float(cfg.get("max_daily_loss_inr", 4000.0))
    closed_rows = conn.execute(
        "SELECT net_pnl FROM trades WHERE trade_date = ? AND status = 'CLOSED'",
        (today_str,),
    ).fetchall()
    open_rows = conn.execute(
        "SELECT risk_inr, entry_price, qty FROM trades WHERE status = 'OPEN'"
    ).fetchall()

    realized_net = round(sum(float(r["net_pnl"] or 0.0) for r in closed_rows), 2)
    realized_loss = round(max(0.0, -realized_net), 2)
    open_risk = round(sum(float(r["risk_inr"] or 0.0) for r in open_rows), 2)
    open_exposure = round(sum(float(r["entry_price"]) * int(r["qty"]) for r in open_rows), 2)
    committed_risk = round(realized_loss + open_risk, 2)
    remaining_risk = round(max_daily - committed_risk, 2)

    return {
        "max_daily_loss_inr": max_daily,
        "realized_net_pnl": realized_net,
        "realized_loss": realized_loss,
        "open_risk": open_risk,
        "open_exposure": open_exposure,
        "committed_risk": committed_risk,
        "remaining_risk": remaining_risk,
        "breached": realized_loss >= max_daily,
    }


# ---------------------------------------------------------------------------
# Yahoo Finance Data Layer (.NS / .BO preserved)
# ---------------------------------------------------------------------------

def normalize_symbol(symbol):
    """Ensure NSE/BSE Yahoo Finance suffix is preserved (defaults plain symbols to .NS)."""
    s = str(symbol or "").strip().upper()
    if not s:
        raise PaperTraderError("Symbol cannot be empty.")
    if s.endswith((".NS", ".BO")):
        return s
    if "." in s:
        return s
    return s + ".NS"


def yahoo_get_json(path, timeout=15):
    """Fetch JSON from Yahoo Finance query2 with query1 fallback and single 429 retry."""
    last_err = "no response"
    for host in HOSTS:
        url = f"https://{host}.finance.yahoo.com{path}"
        for attempt in (0, 1):
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8", "replace"))
            except urllib.error.HTTPError as exc:
                last_err = f"HTTP {exc.code}"
                if exc.code == 429 and attempt == 0:
                    time.sleep(2.0)
                    continue
                if exc.code == 429 or exc.code >= 500:
                    break
                raise PaperTraderError(f"Yahoo Finance returned {last_err} for {url}")
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last_err = str(exc)
                break
    raise PaperTraderError(f"Yahoo Finance request failed ({last_err})")


def fetch_chart_bars(symbol, rng="1d", interval="5m"):
    """Fetch Yahoo v8 chart metadata and clean OHLCV bars in IST."""
    ysym = normalize_symbol(symbol)
    path = f"/v8/finance/chart/{urllib.parse.quote(ysym)}?range={rng}&interval={interval}"
    data = yahoo_get_json(path)
    res_list = (data.get("chart") or {}).get("result") or []
    if not res_list:
        err = (data.get("chart") or {}).get("error") or {}
        raise PaperTraderError(f"No chart data for {ysym}: {err.get('description') or 'unknown symbol'}")
    r = res_list[0]
    meta = r.get("meta") or {}
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0] or {}
    stamps = r.get("timestamp") or []

    bars = []
    for i, ts in enumerate(stamps):
        closes = q.get("close") or []
        c = closes[i] if i < len(closes) else None
        if ts is None or c is None:
            continue
        opens = q.get("open") or []
        highs = q.get("high") or []
        lows = q.get("low") or []
        vols = q.get("volume") or []
        dt_utc = EPOCH_UTC + datetime.timedelta(seconds=int(ts))
        dt_ist = dt_utc.astimezone(IST)
        bars.append({
            "t": int(ts),
            "dt": dt_ist,
            "o": float(opens[i] if i < len(opens) and opens[i] is not None else c),
            "h": float(highs[i] if i < len(highs) and highs[i] is not None else c),
            "l": float(lows[i] if i < len(lows) and lows[i] is not None else c),
            "c": float(c),
            "v": int(vols[i] if i < len(vols) and vols[i] is not None else 0),
        })

    rmt = meta.get("regularMarketTime")
    data_dt = (EPOCH_UTC + datetime.timedelta(seconds=int(rmt))).astimezone(IST) if rmt else None
    price = meta.get("regularMarketPrice")
    if price is None and bars:
        price = bars[-1]["c"]
    prev_close = meta.get("previousClose") or meta.get("chartPreviousClose")
    return {
        "symbol": str(meta.get("symbol") or ysym).upper(),
        "price": float(price) if price is not None else None,
        "prev_close": float(prev_close) if prev_close is not None else None,
        "data_time": data_dt,
        "bars": bars,
    }


def fetch_yahoo_news(symbol, count=3):
    """Fetch recent headlines for a symbol."""
    ysym = normalize_symbol(symbol)
    path = f"/v1/finance/search?q={urllib.parse.quote(ysym)}&newsCount={count}"
    try:
        data = yahoo_get_json(path, timeout=10)
        return [
            {"title": n.get("title", ""), "publisher": n.get("publisher", "Yahoo")}
            for n in (data.get("news") or [])[:count]
            if n.get("title")
        ]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Core Commands
# ---------------------------------------------------------------------------

def cmd_scan(cfg, max_confirm=40):
    """Scan NSE universe via nse_bridge.py (ORB intraday when open, daily setups when closed)."""
    st = market_status(cfg)
    print(st["reason"])
    if not os.path.isfile(BRIDGE_PATH):
        raise PaperTraderError(f"Missing bridge script at {BRIDGE_PATH}")

    now_t = st["now"].time()
    use_orb = st["open"] and now_t >= datetime.time(9, 35) and not st["past_cutoff"]
    if use_orb:
        cmd = [
            sys.executable, BRIDGE_PATH, "scan", "orb",
            "--min-price", "20", "--min-volume", "500000", "--max-confirm", str(max_confirm),
        ]
        mode_label = "ORB intraday scan"
    else:
        cmd = [
            sys.executable, BRIDGE_PATH, "scan", "daily",
            "--min-price", "20", "--min-volume", "500000",
        ]
        mode_label = "Daily pre-market/after-hours scan"

    print(f"Running {mode_label} over Nifty 500 universe...")
    proc = subprocess.run(cmd, cwd=WORKSPACE, capture_output=True, text=True)
    output = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    output = output.strip()
    if output:
        print(output)
    log_event(f"SCAN ({mode_label}) exit={proc.returncode}")
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        scan_log = os.path.join(LOG_DIR, f"scan_{st['now'].strftime('%Y%m%d')}.log")
        with open(scan_log, "a", encoding="utf-8") as fh:
            fh.write(f"\n--- {st['now'].strftime('%Y-%m-%d %H:%M:%S IST')} ({mode_label}) ---\n{output}\n")
    except OSError:
        pass
    return proc.returncode


def cmd_analyze(symbol, cfg):
    """Analyze an NSE ticker: 15-min opening range, ORB trigger, sizer suggestion, and headlines."""
    ysym = normalize_symbol(symbol)
    st = market_status(cfg)
    print(f"\n{'='*60}")
    print(f"  NSE ANALYSIS — {ysym}  ({st['now'].strftime('%a %d %b %Y %H:%M IST')})")
    print(f"  Market: {st['reason']}")
    print(f"{'='*60}")

    rng = "1d" if st["open"] else "5d"
    chart = fetch_chart_bars(ysym, rng=rng, interval="5m")
    bars = chart["bars"]
    if not bars:
        raise PaperTraderError(f"No 5-minute bars returned for {ysym}.")

    session_date = st["now"].date() if st["open"] else bars[-1]["dt"].date()
    day_bars = [
        b for b in bars
        if b["dt"].date() == session_date and MARKET_OPEN <= b["dt"].time() < MARKET_CLOSE
    ]
    if not day_bars:
        session_date = bars[-1]["dt"].date()
        day_bars = [
            b for b in bars
            if b["dt"].date() == session_date and MARKET_OPEN <= b["dt"].time() < MARKET_CLOSE
        ]

    if not day_bars:
        raise PaperTraderError(f"No regular-session NSE bars found for {ysym}.")

    or_end_dt = datetime.datetime.combine(session_date, datetime.time(9, 30), tzinfo=IST)
    or_bars = [b for b in day_bars if b["dt"] < or_end_dt]
    closed_bars = [
        b for b in day_bars
        if (b["t"] % 300 == 0) and (b["dt"] + datetime.timedelta(minutes=5) <= st["now"])
    ]

    last_price = chart["price"] or day_bars[-1]["c"]
    prev_close = chart["prev_close"]
    chg_str = ""
    if prev_close:
        pct = 100.0 * (last_price / prev_close - 1.0)
        chg_str = f" ({pct:+.2f}% vs prev close ₹{prev_close:,.2f})"

    print(f"  Session Date:  {session_date.isoformat()}")
    print(f"  Latest Price:  ₹{last_price:,.2f}{chg_str}")

    if len(or_bars) >= 1:
        or_high = max(b["h"] for b in or_bars)
        or_low = min(b["l"] for b in or_bars)
        or_mid = (or_high + or_low) / 2.0
        print(f"  Opening Range (09:15–09:30): High ₹{or_high:,.2f} | Low ₹{or_low:,.2f} | Mid ₹{or_mid:,.2f} ({len(or_bars)}/3 bars)")

        after_or = [b for b in closed_bars if b["dt"] >= or_end_dt]
        trigger_bar = next((b for b in after_or if b["c"] > or_high), None)
        if trigger_bar:
            trig_time = (trigger_bar["dt"] + datetime.timedelta(minutes=5)).strftime("%H:%M IST")
            print(f"  ORB Status:    TRIGGERED at {trig_time} — close ₹{trigger_bar['c']:,.2f} > ₹{or_high:,.2f}")
            entry_ref = trigger_bar["c"]
        else:
            last_closed = closed_bars[-1] if closed_bars else day_bars[-1]
            diff = or_high - last_closed["c"]
            print(f"  ORB Status:    WAITING — last closed ₹{last_closed['c']:,.2f} (₹{abs(diff):.2f} {'below' if diff >= 0 else 'above'} OR high)")
            entry_ref = max(last_price, or_high + nse_tick(or_high))

        if entry_ref > or_mid:
            plan = size_trade(entry_ref, or_mid, None, cfg)
            print(
                f"  Suggested Setup (OR-Mid Stop, 2R Target):\n"
                f"    Entry ₹{plan['entry']:,.2f} | Stop ₹{plan['stop']:,.2f} | Target ₹{plan['target']:,.2f} | "
                f"Qty {plan['qty']} shares | Est. Charges ₹{plan['est_total_charges']:.2f} | Risk ₹{plan['risk_inr']:.2f}"
            )
    else:
        print("  Opening Range: Forming / insufficient opening bars.")

    news = fetch_yahoo_news(ysym, count=3)
    if news:
        print("  Recent Headlines:")
        for item in news:
            print(f"    • {item['title']} [{item['publisher']}]")
    print(f"{'='*60}\n")
    log_event(f"ANALYZE {ysym} price=₹{last_price:.2f} session={session_date.isoformat()}")
    return 0


def cmd_trade(symbol, entry, stop, cfg, target=None, custom_qty=None, force=False, notes=None):
    """Validate risk/market rules, size the trade, and insert an OPEN paper trade in SQLite."""
    ysym = normalize_symbol(symbol)
    st = market_status(cfg)

    if not force:
        if not st["open"]:
            raise PaperTraderError(f"Cannot open trade: {st['reason']}. (Use --force for after-hours simulation.)")
        if st["past_cutoff"]:
            raise PaperTraderError(
                f"Cannot open new trade after entry cutoff {st['no_entries_after']} IST "
                f"(current time {st['now'].strftime('%H:%M IST')})."
            )

    sized = size_trade(entry, stop, target, cfg, custom_qty=custom_qty)
    max_loss_trade = float(cfg.get("max_loss_per_trade_inr", 2000.0))
    if sized["risk_inr"] > max_loss_trade * 1.15 and custom_qty is not None:
        raise PaperTraderError(
            f"Trade risk ₹{sized['risk_inr']:.2f} exceeds max_loss_per_trade_inr ₹{max_loss_trade:.2f}."
        )

    conn = get_db()
    try:
        guard = daily_loss_status(conn, st["today"], cfg)
        if guard["breached"]:
            raise PaperTraderError(
                f"DAILY LOSS GUARD BLOCKED: today's realized loss ₹{guard['realized_loss']:,.2f} "
                f"already reached max_daily_loss_inr ₹{guard['max_daily_loss_inr']:,.2f}."
            )
        if guard["committed_risk"] + sized["risk_inr"] > guard["max_daily_loss_inr"]:
            raise PaperTraderError(
                f"DAILY LOSS GUARD BLOCKED: realized loss (₹{guard['realized_loss']:,.2f}) + "
                f"open risk (₹{guard['open_risk']:,.2f}) + new trade risk (₹{sized['risk_inr']:,.2f}) = "
                f"₹{guard['committed_risk'] + sized['risk_inr']:,.2f} > limit ₹{guard['max_daily_loss_inr']:,.2f}."
            )

        capital = float(cfg.get("capital_inr", 200000.0))
        if guard["open_exposure"] + sized["trade_value"] > capital:
            raise PaperTraderError(
                f"CAPITAL GUARD BLOCKED: open exposure ₹{guard['open_exposure']:,.2f} + "
                f"new order ₹{sized['trade_value']:,.2f} exceeds capital_inr ₹{capital:,.2f}."
            )

        opened_at = st["now"].strftime("%Y-%m-%d %H:%M:%S IST")
        cur = conn.execute(
            """
            INSERT INTO trades (
                symbol, side, qty, entry_price, stop_price, target_price,
                status, buy_charges, total_charges, risk_inr,
                opened_at, trade_date, notes
            ) VALUES (?, 'BUY', ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?)
            """,
            (
                ysym,
                sized["qty"],
                sized["entry"],
                sized["stop"],
                sized["target"],
                sized["buy_charges"],
                sized["buy_charges"],
                sized["risk_inr"],
                opened_at,
                st["today"],
                notes or "",
            ),
        )
        conn.commit()
        trade_id = cur.lastrowid
    finally:
        conn.close()

    msg = (
        f"PAPER BUY #{trade_id}: {sized['qty']} {ysym} @ ₹{sized['entry']:.2f} | "
        f"Stop ₹{sized['stop']:.2f} | Target ₹{sized['target']:.2f} | "
        f"Risk ₹{sized['risk_inr']:.2f} | Flat by {st['flat_by']} IST"
    )
    print(f"\n{'='*60}")
    print(f"  {msg}")
    print(f"  Position Value:   ₹{sized['trade_value']:,.2f}")
    print(f"  Buy Charges:      ₹{sized['buy_charges']:.2f} (est. round-trip ₹{sized['est_total_charges']:.2f})")
    print(f"  Daily Risk Used:  ₹{guard['committed_risk'] + sized['risk_inr']:,.2f} / ₹{guard['max_daily_loss_inr']:,.2f}")
    print("  Mode: PAPER ONLY — no broker order placed.")
    print(f"{'='*60}\n")

    log_event(msg)
    send_telegram(cfg, msg)
    return trade_id


def close_trade_record(conn, row, exit_price, reason, cfg, now_dt=None):
    """Close an OPEN SQLite trade row with exact sell-side charges and net P&L."""
    dt = now_dt or now_ist()
    exit_r = round_to_tick(float(exit_price), "nearest")
    qty = int(row["qty"])
    entry_p = float(row["entry_price"])

    rt_charges = calculate_round_trip_charges(entry_p, exit_r, qty, cfg)
    buy_charges = float(row["buy_charges"]) if float(row["buy_charges"]) > 0 else rt_charges["buy_charges"]
    sell_charges = rt_charges["sell_charges"]
    total_charges = round(buy_charges + sell_charges, 2)
    gross_pnl = round((exit_r - entry_p) * qty, 2)
    net_pnl = round(gross_pnl - total_charges, 2)
    closed_at = dt.strftime("%Y-%m-%d %H:%M:%S IST")

    conn.execute(
        """
        UPDATE trades
        SET exit_price = ?, status = 'CLOSED', exit_reason = ?,
            buy_charges = ?, sell_charges = ?, total_charges = ?,
            gross_pnl = ?, net_pnl = ?, closed_at = ?
        WHERE id = ?
        """,
        (
            exit_r,
            reason,
            buy_charges,
            sell_charges,
            total_charges,
            gross_pnl,
            net_pnl,
            closed_at,
            row["id"],
        ),
    )
    conn.commit()
    return {
        "id": row["id"],
        "symbol": row["symbol"],
        "qty": qty,
        "entry_price": entry_p,
        "exit_price": exit_r,
        "reason": reason,
        "buy_charges": buy_charges,
        "sell_charges": sell_charges,
        "total_charges": total_charges,
        "gross_pnl": gross_pnl,
        "net_pnl": net_pnl,
        "closed_at": closed_at,
    }


def cmd_close(trade_id, exit_price, cfg, reason="MANUAL"):
    """Manually close an open paper trade by ID at the given exit price."""
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
        if not row:
            raise PaperTraderError(f"Trade #{trade_id} not found in {DB_PATH}.")
        if row["status"] != "OPEN":
            raise PaperTraderError(f"Trade #{trade_id} ({row['symbol']}) is already CLOSED.")
        res = close_trade_record(conn, row, exit_price, reason, cfg)
    finally:
        conn.close()

    msg = (
        f"CLOSED #{res['id']} {res['symbol']} ({res['reason']}): {res['qty']} sh "
        f"₹{res['entry_price']:.2f} -> ₹{res['exit_price']:.2f} | "
        f"Gross ₹{res['gross_pnl']:+,.2f} | Charges ₹{res['total_charges']:.2f} | Net ₹{res['net_pnl']:+,.2f}"
    )
    print(f"\n  {msg}\n")
    log_event(msg)
    send_telegram(cfg, msg)
    return res


def cmd_exits(cfg):
    """Check all OPEN trades against live Yahoo prices and dynamic flat_by IST square-off."""
    st = market_status(cfg)
    conn = get_db()
    closed_events = []
    open_checks = []
    try:
        rows = conn.execute("SELECT * FROM trades WHERE status = 'OPEN' ORDER BY id").fetchall()
        if not rows:
            print(f"[{st['now'].strftime('%H:%M:%S IST')}] No OPEN trades in paper_trades.db.")
            return 0

        if st["phase"] in ("PRE_OPEN", "WEEKEND", "HOLIDAY"):
            print(f"[{st['now'].strftime('%H:%M:%S IST')}] {st['reason']} — {len(rows)} OPEN trade(s) held until market open.")
            for row in rows:
                print(
                    f"  OPEN #{row['id']} {row['symbol']}: {row['qty']} sh | Entry ₹{row['entry_price']:.2f} | "
                    f"Stop ₹{row['stop_price']:.2f} | Target ₹{row['target_price']:.2f}"
                )
            return 0

        for row in rows:
            sym = row["symbol"]
            try:
                chart = fetch_chart_bars(sym, rng="1d", interval="5m")
                live_price = chart["price"]
            except PaperTraderError as exc:
                print(f"  #{row['id']} {sym}: quote fetch failed ({exc})")
                log_event(f"EXIT CHECK #{row['id']} {sym} quote error: {exc}")
                continue

            if live_price is None:
                print(f"  #{row['id']} {sym}: no live price available")
                continue

            stop_p = float(row["stop_price"])
            target_p = float(row["target_price"])
            entry_p = float(row["entry_price"])
            qty = int(row["qty"])

            reason = None
            exit_px = live_price
            if live_price <= stop_p:
                reason = "STOP"
                exit_px = live_price
            elif live_price >= target_p:
                reason = "TARGET"
                exit_px = live_price
            elif st["past_flat_by"] and (st["open"] or st["phase"] == "AFTER_CLOSE"):
                reason = "SQUARE_OFF"
                exit_px = live_price

            if reason:
                res = close_trade_record(conn, row, exit_px, reason, cfg, now_dt=st["now"])
                closed_events.append(res)
                msg = (
                    f"EXIT TRIGGERED #{res['id']} {sym} [{reason}] @ ₹{res['exit_price']:.2f} | "
                    f"Net P&L ₹{res['net_pnl']:+,.2f}"
                )
                print(f"  {msg}")
                log_event(msg)
                send_telegram(cfg, msg)
            else:
                unreal_gross = round((live_price - entry_p) * qty, 2)
                rt = calculate_round_trip_charges(entry_p, live_price, qty, cfg)
                unreal_net = round(unreal_gross - rt["total"], 2)
                open_checks.append((row, live_price, unreal_net))
                print(
                    f"  OPEN #{row['id']} {sym}: {qty} sh | Entry ₹{entry_p:.2f} | Live ₹{live_price:.2f} | "
                    f"Stop ₹{stop_p:.2f} | Target ₹{target_p:.2f} | Est Net P&L ₹{unreal_net:+,.2f} "
                    f"(flat by {st['flat_by']} IST)"
                )
    finally:
        conn.close()
    return len(closed_events)


def cmd_monitor(cfg, interval=30, once=False):
    """Monitor open trades continuously until all closed or past market close / flat_by."""
    print(f"Starting exit monitor (poll every {interval}s, flat_by {cfg.get('flat_by', '15:10')} IST)...")
    log_event(f"MONITOR started interval={interval}s flat_by={cfg.get('flat_by', '15:10')}")
    while True:
        st = market_status(cfg)
        cmd_exits(cfg)
        conn = get_db()
        try:
            remaining = conn.execute("SELECT COUNT(*) FROM trades WHERE status = 'OPEN'").fetchone()[0]
        finally:
            conn.close()

        if once:
            break
        if remaining == 0:
            print("All trades closed. Monitor stopping.")
            log_event("MONITOR stopped: no open trades remaining.")
            break
        if not st["open"] and st["phase"] in ("AFTER_CLOSE", "WEEKEND", "HOLIDAY"):
            print(f"Monitor stopping: {st['reason']}")
            log_event(f"MONITOR stopped: {st['reason']}")
            break
        time.sleep(max(1, interval))
    return 0


def cmd_pnl(cfg):
    """Show open positions (live MTM), closed trades, Indian charges, and daily risk budget."""
    st = market_status(cfg)
    conn = get_db()
    try:
        all_rows = conn.execute("SELECT * FROM trades ORDER BY id").fetchall()
        guard = daily_loss_status(conn, st["today"], cfg)
    finally:
        conn.close()

    open_rows = [r for r in all_rows if r["status"] == "OPEN"]
    closed_rows = [r for r in all_rows if r["status"] == "CLOSED"]

    print(f"\n{'='*72}")
    print(f"  NSE PAPER TRADER P&L SUMMARY — {st['now'].strftime('%d %b %Y %H:%M IST')}")
    print(f"  Capital: ₹{float(cfg.get('capital_inr', 200000)):,.2f} | Daily Loss Limit: ₹{guard['max_daily_loss_inr']:,.2f} | Flat by: {st['flat_by']} IST")
    print(f"{'='*72}")

    unrealized_net_total = 0.0
    print(f"\nOPEN POSITIONS ({len(open_rows)}):")
    if not open_rows:
        print("  (none)")
    for r in open_rows:
        qty = int(r["qty"])
        entry_p = float(r["entry_price"])
        live_px = None
        try:
            live_px = fetch_chart_bars(r["symbol"], rng="1d", interval="5m")["price"]
        except PaperTraderError:
            live_px = None
        if live_px is not None:
            gross = round((live_px - entry_p) * qty, 2)
            ch = calculate_round_trip_charges(entry_p, live_px, qty, cfg)["total"]
            net = round(gross - ch, 2)
            unrealized_net_total += net
            px_str = f"Live ₹{live_px:,.2f} | Unrl Net ₹{net:+,.2f}"
        else:
            px_str = "Live unavailable"
        print(
            f"  #{r['id']} {r['symbol']:<14} {qty:>4} sh | Entry ₹{entry_p:,.2f} | "
            f"SL ₹{r['stop_price']:,.2f} | TGT ₹{r['target_price']:,.2f} | {px_str}"
        )

    realized_gross = round(sum(float(r["gross_pnl"] or 0.0) for r in closed_rows), 2)
    realized_charges = round(sum(float(r["total_charges"] or 0.0) for r in closed_rows), 2)
    realized_net = round(sum(float(r["net_pnl"] or 0.0) for r in closed_rows), 2)
    wins = sum(1 for r in closed_rows if float(r["net_pnl"] or 0.0) > 0)

    print(f"\nCLOSED TRADES ({len(closed_rows)}):")
    if not closed_rows:
        print("  (none)")
    for r in closed_rows:
        print(
            f"  #{r['id']} {r['symbol']:<14} {int(r['qty']):>4} sh | ₹{r['entry_price']:,.2f} -> ₹{r['exit_price']:,.2f} "
            f"[{r['exit_reason']}] | Gross ₹{float(r['gross_pnl']):+,.2f} | Chg ₹{float(r['total_charges']):.2f} | "
            f"Net ₹{float(r['net_pnl']):+,.2f}"
        )

    win_rate = (100.0 * wins / len(closed_rows)) if closed_rows else 0.0
    print("\nSUMMARY:")
    print(f"  Realized Gross P&L:   ₹{realized_gross:+,.2f}")
    print(f"  Total Charges Paid:   ₹{realized_charges:,.2f}")
    print(f"  Realized Net P&L:     ₹{realized_net:+,.2f} (Win rate: {win_rate:.1f}%)")
    if open_rows:
        print(f"  Unrealized Net P&L:   ₹{unrealized_net_total:+,.2f}")
    print(
        f"  Today Risk Guard:     Realized loss ₹{guard['realized_loss']:,.2f} + Open risk ₹{guard['open_risk']:,.2f} "
        f"= ₹{guard['committed_risk']:,.2f} / ₹{guard['max_daily_loss_inr']:,.2f} "
        f"(Remaining ₹{guard['remaining_risk']:,.2f})"
    )
    print(f"{'='*72}\n")
    return 0


# ---------------------------------------------------------------------------
# Interactive Menu & CLI
# ---------------------------------------------------------------------------

def interactive_menu(cfg):
    """Run interactive terminal menu when no CLI action flags are passed."""
    while True:
        st = market_status(cfg)
        print("\n=== NSE PAPER TRADER (IST) ===")
        print(f"Status: {st['reason']}")
        print(f"Rules:  Capital ₹{float(cfg.get('capital_inr', 200000)):,.0f} | Cutoff {st['no_entries_after']} IST | Flat by {st['flat_by']} IST")
        print("1. Scan NSE Market (--scan)")
        print("2. Analyze Stock (--analyze SYMBOL)")
        print("3. Enter Paper Trade (--trade SYMBOL ENTRY STOP)")
        print("4. Check Live Exits Now (--exits)")
        print("5. Monitor Open Trades (--monitor)")
        print("6. Close Trade Manually (--close ID PRICE)")
        print("7. View P&L & Positions (--pnl)")
        print("0. Exit")
        try:
            choice = input("Choose [0-7]: ").strip()
        except EOFError:
            break

        try:
            if choice == "0":
                break
            elif choice == "1":
                cmd_scan(cfg)
            elif choice == "2":
                sym = input("Ticker (e.g. RELIANCE or RELIANCE.NS): ").strip()
                cmd_analyze(sym, cfg)
            elif choice == "3":
                sym = input("Ticker: ").strip()
                entry = float(input("Entry price (₹): ").strip())
                stop = float(input("Stop price (₹): ").strip())
                tgt_raw = input("Target price (₹, blank for 2R): ").strip()
                target = float(tgt_raw) if tgt_raw else None
                cmd_trade(sym, entry, stop, cfg, target=target)
            elif choice == "4":
                cmd_exits(cfg)
            elif choice == "5":
                iv_raw = input("Poll interval seconds [30]: ").strip()
                iv = int(iv_raw) if iv_raw else 30
                cmd_monitor(cfg, interval=iv)
            elif choice == "6":
                tid = int(input("Trade ID: ").strip())
                px = float(input("Exit price (₹): ").strip())
                cmd_close(tid, px, cfg)
            elif choice == "7":
                cmd_pnl(cfg)
            else:
                print("Invalid choice.")
        except (ValueError, PaperTraderError) as exc:
            print(f"Error: {exc}")
    return 0


def build_parser():
    ap = argparse.ArgumentParser(
        description="NSE Paper Trading Runner (SQLite persistence, Indian charges, IST exit monitor)."
    )
    ap.add_argument("--scan", action="store_true", help="Scan NSE Nifty 500 for ORB/daily setups")
    ap.add_argument("--analyze", metavar="SYMBOL", help="Analyze NSE stock (ORB, sizer, news)")
    ap.add_argument(
        "--trade",
        nargs=3,
        metavar=("SYMBOL", "ENTRY", "STOP"),
        help="Enter a paper BUY trade: --trade SYMBOL ENTRY STOP",
    )
    ap.add_argument("--target", type=float, help="Optional target price for --trade (default 2R)")
    ap.add_argument("--qty", type=int, help="Optional share quantity override for --trade")
    ap.add_argument("--notes", help="Optional notes for --trade")
    ap.add_argument("--force", action="store_true", help="Allow --trade when market is closed / past cutoff")
    ap.add_argument(
        "--close",
        nargs=2,
        metavar=("TRADE_ID", "EXIT_PRICE"),
        help="Manually close an open paper trade: --close TRADE_ID EXIT_PRICE",
    )
    ap.add_argument("--reason", default="MANUAL", help="Exit reason for --close (default MANUAL)")
    ap.add_argument("--pnl", action="store_true", help="Show open positions, closed trades, and P&L summary")
    ap.add_argument("--exits", action="store_true", help="Check live prices & flat_by for all open trades")
    ap.add_argument("--monitor", action="store_true", help="Continuously monitor open trades for exits")
    ap.add_argument("--interval", type=int, default=30, help="Polling interval in seconds for --monitor (default 30)")
    ap.add_argument("--once", action="store_true", help="Run single exit check pass in --monitor")
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    cfg = load_config()
    get_db().close()

    try:
        if args.scan:
            return cmd_scan(cfg)
        if args.analyze:
            return cmd_analyze(args.analyze, cfg)
        if args.trade:
            sym, entry_s, stop_s = args.trade
            cmd_trade(
                sym,
                float(entry_s),
                float(stop_s),
                cfg,
                target=args.target,
                custom_qty=args.qty,
                force=args.force,
                notes=args.notes,
            )
            return 0
        if args.close:
            tid_s, px_s = args.close
            cmd_close(int(tid_s), float(px_s), cfg, reason=args.reason)
            return 0
        if args.pnl:
            return cmd_pnl(cfg)
        if args.exits:
            cmd_exits(cfg)
            return 0
        if args.monitor:
            return cmd_monitor(cfg, interval=args.interval, once=args.once)
        return interactive_menu(cfg)
    except (ValueError, PaperTraderError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        log_event(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
