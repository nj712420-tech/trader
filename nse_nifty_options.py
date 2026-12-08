#!/usr/bin/env python3
"""
Nifty 50 Index Options (CE / PE) Signal, Sizing & Paper Trading Engine
======================================================================
Self-contained Nifty 50 options engine inside ~/nse_trading:
  1. Fetches ^NSEI spot & 5-minute bars (yfinance with Yahoo JSON fallback).
  2. Computes 09:15-09:30 IST Opening Range (OR High, OR Low, OR Mid) plus
     EMA-20 (and VWAP when index volume > 0) for Bullish (CE) / Bearish (PE) signals.
  3. Selects ATM or 1-strike ITM strike (50-pt grid) and fetches NSE Option Chain
     with session cookie warmup + Black-Scholes (live ^INDIAVIX) fallback.
  4. Sizes lots within capital_inr & max_loss_per_trade_inr, computes ₹0.05 tick SL/Target
     and F&O charges (brokerage, STT, exchange txn, SEBI, stamp duty, GST).
  5. Persists trades in SQLite options_paper_trades.db (table: option_trades),
     enforces max_daily_loss_inr guard, and monitors live exits & 15:10 IST square-off.

Paper trading / education only — never places live orders.
"""

import argparse
import datetime
import http.cookiejar
import json
import math
import os
import re
import sqlite3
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
DB_PATH = os.path.join(WORKSPACE, "options_paper_trades.db")
LOG_DIR = os.path.join(WORKSPACE, "logs")
LOG_PATH = os.path.join(LOG_DIR, "nifty_options.log")

HOSTS = ("query2", "query1")
YAHOO_UA = "Mozilla/5.0 (compatible; nse-nifty-options/2.0; +https://github.com/Jakeschincariol/day-trader-skill)"
BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

NSE_HOLIDAYS_2026 = {
    datetime.date(2026, 1, 26),
    datetime.date(2026, 3, 25),
    datetime.date(2026, 4, 2),
    datetime.date(2026, 4, 10),
    datetime.date(2026, 4, 14),
    datetime.date(2026, 5, 1),
    datetime.date(2026, 8, 15),
    datetime.date(2026, 10, 2),
    datetime.date(2026, 10, 22),
    datetime.date(2026, 11, 5),
    datetime.date(2026, 12, 25),
}

MARKET_OPEN = datetime.time(9, 15)
MARKET_CLOSE = datetime.time(15, 30)
OPTION_TICK = 0.05
STRIKE_STEP = 50
DEFAULT_LOT_SIZE = 75
RISK_FREE_RATE = 0.065

DEFAULT_CONFIG = {
    "capital_inr": 200000.0,
    "max_loss_per_trade_inr": 2000.0,
    "max_daily_loss_inr": 4000.0,
    "max_position_pct": 100.0,
    "no_entries_after": "15:00",
    "flat_by": "15:10",
    "nifty_lot_size": DEFAULT_LOT_SIZE,
    "notify": {
        "telegram_bot_token": "",
        "telegram_chat_id": "",
    },
}


class OptionsError(Exception):
    """Domain or data error with clear user-facing explanation."""


# ---------------------------------------------------------------------------
# Time, Config, Logging, and Notifications
# ---------------------------------------------------------------------------

def now_ist():
    """Return current timezone-aware datetime in IST."""
    return datetime.datetime.now(IST)


def log_event(message):
    """Append timestamped IST message to logs/nifty_options.log."""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        ts = now_ist().strftime("%Y-%m-%d %H:%M:%S IST")
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {message}\n")
    except OSError:
        pass


def load_config(path=CONFIG_PATH):
    """Load workspace config.json without modifying it, filling safe defaults."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError) as exc:
            raise OptionsError(f"Failed to read config at {path}: {exc}")
        if isinstance(raw, dict):
            for k, v in raw.items():
                if k == "notify" and isinstance(v, dict):
                    merged = dict(cfg.get("notify", {}))
                    merged.update(v)
                    cfg["notify"] = merged
                elif v is not None:
                    cfg[k] = v
    if not cfg.get("no_entries_after"):
        cfg["no_entries_after"] = "15:00"
    if not cfg.get("flat_by"):
        cfg["flat_by"] = "15:10"
    if not cfg.get("nifty_lot_size"):
        cfg["nifty_lot_size"] = DEFAULT_LOT_SIZE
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


def market_status(cfg, dt=None):
    """Check NSE market status, entry cutoff, and square-off time in IST."""
    now = dt or now_ist()
    now = now.replace(tzinfo=IST) if now.tzinfo is None else now.astimezone(IST)
    today = now.date()
    cur_t = now.time()

    cutoff_str = str(cfg.get("no_entries_after") or "15:00")
    flat_by_str = str(cfg.get("flat_by") or "15:10")
    cutoff_t = parse_hhmm(cutoff_str, datetime.time(15, 0))
    flat_by_t = parse_hhmm(flat_by_str, datetime.time(15, 10))

    if today.weekday() >= 5:
        return {
            "open": False, "phase": "WEEKEND", "now": now, "today": today.isoformat(),
            "reason": f"NSE CLOSED — {now.strftime('%A %d %b %Y %H:%M IST')} (Weekend)",
            "can_enter": False, "past_cutoff": True, "past_flat_by": False,
            "no_entries_after": cutoff_str, "flat_by": flat_by_str,
        }
    if today in NSE_HOLIDAYS_2026:
        return {
            "open": False, "phase": "HOLIDAY", "now": now, "today": today.isoformat(),
            "reason": f"NSE CLOSED — {now.strftime('%A %d %b %Y %H:%M IST')} (Market Holiday)",
            "can_enter": False, "past_cutoff": True, "past_flat_by": False,
            "no_entries_after": cutoff_str, "flat_by": flat_by_str,
        }
    if cur_t < MARKET_OPEN:
        opens_at = datetime.datetime.combine(today, MARKET_OPEN, tzinfo=IST)
        mins = int((opens_at - now).total_seconds() // 60)
        return {
            "open": False, "phase": "PRE_OPEN", "now": now, "today": today.isoformat(),
            "reason": f"NSE CLOSED — {now.strftime('%H:%M IST')} — Opens in {mins} min at 09:15 IST",
            "can_enter": False, "past_cutoff": False, "past_flat_by": False,
            "no_entries_after": cutoff_str, "flat_by": flat_by_str,
        }
    if cur_t >= MARKET_CLOSE:
        return {
            "open": False, "phase": "AFTER_CLOSE", "now": now, "today": today.isoformat(),
            "reason": f"NSE CLOSED — {now.strftime('%H:%M IST')} — Market closed at 15:30 IST",
            "can_enter": False, "past_cutoff": True, "past_flat_by": True,
            "no_entries_after": cutoff_str, "flat_by": flat_by_str,
        }

    mins_left = int((datetime.datetime.combine(today, MARKET_CLOSE, tzinfo=IST) - now).total_seconds() // 60)
    past_cutoff = cur_t >= cutoff_t
    past_flat_by = cur_t >= flat_by_t
    return {
        "open": True, "phase": "OPEN", "now": now, "today": today.isoformat(),
        "reason": f"NSE OPEN — {now.strftime('%H:%M IST')} — Closes in {mins_left} min at 15:30 IST",
        "can_enter": not past_cutoff, "past_cutoff": past_cutoff, "past_flat_by": past_flat_by,
        "no_entries_after": cutoff_str, "flat_by": flat_by_str,
    }


def send_telegram(cfg, text):
    """Send Telegram alert if credentials are configured."""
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
            return bool(json.loads(resp.read().decode("utf-8", "replace")).get("ok"))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Nifty 50 Spot & Intraday Bars (^NSEI, ^INDIAVIX)
# ---------------------------------------------------------------------------

def yahoo_get_json(path, timeout=15):
    """Fetch Yahoo Finance JSON with query2->query1 fallback and single 429 retry."""
    last_err = "no response"
    for host in HOSTS:
        url = f"https://{host}.finance.yahoo.com{path}"
        for attempt in (0, 1):
            req = urllib.request.Request(url, headers={"User-Agent": YAHOO_UA, "Accept": "application/json"})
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
                raise OptionsError(f"Yahoo returned {last_err} for {url}")
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last_err = str(exc)
                break
    raise OptionsError(f"Yahoo request failed ({last_err})")


def fetch_nsei_data(rng="5d", interval="5m"):
    """Fetch Nifty 50 (^NSEI) spot and 5m bars using yfinance if available, else Yahoo JSON."""
    try:
        import yfinance as yf  # type: ignore
        tk = yf.Ticker("^NSEI")
        df = tk.history(period=rng, interval=interval)
        if df is not None and not df.empty:
            bars = []
            for idx, row in df.iterrows():
                dt = idx.to_pydatetime()
                dt_ist = dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
                bars.append({
                    "t": int(dt_ist.timestamp()),
                    "dt": dt_ist,
                    "o": float(row["Open"]),
                    "h": float(row["High"]),
                    "l": float(row["Low"]),
                    "c": float(row["Close"]),
                    "v": int(row["Volume"] or 0),
                })
            spot = float(bars[-1]["c"])
            return {"spot": spot, "prev_close": None, "bars": bars, "source": "yfinance"}
    except Exception:
        pass

    path = f"/v8/finance/chart/{urllib.parse.quote('^NSEI')}?range={rng}&interval={interval}"
    data = yahoo_get_json(path)
    res_list = (data.get("chart") or {}).get("result") or []
    if not res_list:
        raise OptionsError("Yahoo Finance returned no ^NSEI chart data.")
    r = res_list[0]
    meta = r.get("meta") or {}
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0] or {}
    stamps = r.get("timestamp") or []
    opens = q.get("open") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []
    vols = q.get("volume") or []

    bars = []
    for i, ts in enumerate(stamps):
        c = closes[i] if i < len(closes) else None
        if ts is None or c is None:
            continue
        dt_ist = (EPOCH_UTC + datetime.timedelta(seconds=int(ts))).astimezone(IST)
        bars.append({
            "t": int(ts),
            "dt": dt_ist,
            "o": float(opens[i] if i < len(opens) and opens[i] is not None else c),
            "h": float(highs[i] if i < len(highs) and highs[i] is not None else c),
            "l": float(lows[i] if i < len(lows) and lows[i] is not None else c),
            "c": float(c),
            "v": int(vols[i] if i < len(vols) and vols[i] is not None else 0),
        })
    spot = meta.get("regularMarketPrice")
    if spot is None and bars:
        spot = bars[-1]["c"]
    prev_close = meta.get("previousClose") or meta.get("chartPreviousClose")
    return {
        "spot": float(spot),
        "prev_close": float(prev_close) if prev_close is not None else None,
        "bars": bars,
        "source": "yahoo_chart_json",
    }


def fetch_india_vix(default_vix=15.0):
    """Fetch latest India VIX (^INDIAVIX) from Yahoo Finance as IV fallback."""
    try:
        path = f"/v8/finance/chart/{urllib.parse.quote('^INDIAVIX')}?range=1d&interval=5m"
        data = yahoo_get_json(path, timeout=10)
        res = ((data.get("chart") or {}).get("result") or [{}])[0]
        px = (res.get("meta") or {}).get("regularMarketPrice")
        if px and float(px) > 1.0:
            return round(float(px), 2)
    except Exception:
        pass
    return default_vix


# ---------------------------------------------------------------------------
# Technicals & Nifty ORB Signal Engine
# ---------------------------------------------------------------------------

def compute_ema(values, period=20):
    """Compute EMA series and return latest EMA value."""
    if not values:
        return None
    if len(values) < period:
        return sum(values) / len(values)
    k = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    for val in values[period:]:
        ema = (val * k) + (ema * (1.0 - k))
    return round(ema, 2)


def compute_vwap(bars):
    """Compute session VWAP when bar volume > 0; returns None if volume is unavailable."""
    cum_pv = 0.0
    cum_v = 0
    for b in bars:
        v = int(b.get("v") or 0)
        if v <= 0:
            continue
        typical = (b["h"] + b["l"] + b["c"]) / 3.0
        cum_pv += typical * v
        cum_v += v
    if cum_v <= 0:
        return None
    return round(cum_pv / cum_v, 2)


def analyze_nifty_orb(nsei_data, st):
    """Compute 09:15-09:30 IST Opening Range, EMA-20, VWAP, and CE/PE signal."""
    bars = nsei_data["bars"]
    if not bars:
        raise OptionsError("No ^NSEI 5-minute bars available.")

    now = st["now"]
    target_date = now.date() if st["open"] or st["phase"] == "AFTER_CLOSE" else bars[-1]["dt"].date()
    session_bars = [
        b for b in bars
        if b["dt"].date() == target_date and MARKET_OPEN <= b["dt"].time() < MARKET_CLOSE
    ]
    if not session_bars:
        target_date = bars[-1]["dt"].date()
        session_bars = [
            b for b in bars
            if b["dt"].date() == target_date and MARKET_OPEN <= b["dt"].time() < MARKET_CLOSE
        ]
    if not session_bars:
        raise OptionsError("No regular-session Nifty 50 bars found.")

    or_end_dt = datetime.datetime.combine(target_date, datetime.time(9, 30), tzinfo=IST)
    or_bars = [b for b in session_bars if b["dt"] < or_end_dt]
    closed_bars = [
        b for b in session_bars
        if (b["t"] % 300 == 0) and (b["dt"] + datetime.timedelta(minutes=5) <= now)
    ]

    ema20 = compute_ema([b["c"] for b in bars if (b["t"] % 300 == 0)], period=20)
    vwap = compute_vwap(session_bars)

    spot = float(nsei_data["spot"])
    if len(or_bars) < 3 and st["open"] and now.time() < datetime.time(9, 30):
        return {
            "session_date": target_date.isoformat(),
            "spot": spot,
            "prev_close": nsei_data["prev_close"],
            "or_high": max(b["h"] for b in or_bars) if or_bars else spot,
            "or_low": min(b["l"] for b in or_bars) if or_bars else spot,
            "or_mid": spot,
            "or_bars": len(or_bars),
            "ema20": ema20,
            "vwap": vwap,
            "status": "FORMING",
            "option_type": None,
            "trigger_time": None,
            "trigger_spot": None,
            "spot_sl": None,
            "confirm_note": "Opening range (09:15–09:30 IST) still forming",
        }

    or_high = round(max(b["h"] for b in or_bars), 2)
    or_low = round(min(b["l"] for b in or_bars), 2)
    or_mid = round((or_high + or_low) / 2.0, 2)

    cutoff_t = parse_hhmm(st["no_entries_after"], datetime.time(15, 0))
    after_or = [b for b in closed_bars if b["dt"] >= or_end_dt and b["dt"].time() < cutoff_t]

    trig_ce = next((b for b in after_or if b["c"] > or_high), None)
    trig_pe = next((b for b in after_or if b["c"] < or_low), None)

    chosen = None
    option_type = None
    if trig_ce and trig_pe:
        chosen = trig_ce if trig_ce["dt"] <= trig_pe["dt"] else trig_pe
        option_type = "CE" if chosen is trig_ce else "PE"
    elif trig_ce:
        chosen = trig_ce
        option_type = "CE"
    elif trig_pe:
        chosen = trig_pe
        option_type = "PE"

    if not chosen:
        return {
            "session_date": target_date.isoformat(),
            "spot": spot,
            "prev_close": nsei_data["prev_close"],
            "or_high": or_high,
            "or_low": or_low,
            "or_mid": or_mid,
            "or_bars": len(or_bars),
            "ema20": ema20,
            "vwap": vwap,
            "status": "WAITING",
            "option_type": None,
            "trigger_time": None,
            "trigger_spot": None,
            "spot_sl": None,
            "confirm_note": f"Awaiting 5m close > ₹{or_high:,.2f} (CE) or < ₹{or_low:,.2f} (PE)",
        }

    trig_time = (chosen["dt"] + datetime.timedelta(minutes=5)).strftime("%H:%M IST")
    confirms = []
    if ema20 is not None:
        if option_type == "CE":
            confirms.append(f"Spot vs EMA-20 ({ema20:,.2f}): {'BULLISH' if spot >= ema20 else 'below EMA-20 (caution)'}")
        else:
            confirms.append(f"Spot vs EMA-20 ({ema20:,.2f}): {'BEARISH' if spot <= ema20 else 'above EMA-20 (caution)'}")
    if vwap is not None:
        confirms.append(f"VWAP {vwap:,.2f}")
    else:
        confirms.append("VWAP N/A (index volume=0)")

    # Verify whether breakout still holds right now vs faded back past OR-mid
    if option_type == "CE":
        invalidated = spot <= or_mid
        spot_sl = or_mid
        trigger_level = or_high
    else:
        invalidated = spot >= or_mid
        spot_sl = or_mid
        trigger_level = or_low

    return {
        "session_date": target_date.isoformat(),
        "spot": spot,
        "prev_close": nsei_data["prev_close"],
        "or_high": or_high,
        "or_low": or_low,
        "or_mid": or_mid,
        "or_bars": len(or_bars),
        "ema20": ema20,
        "vwap": vwap,
        "status": "INVALIDATED" if invalidated else "TRIGGERED",
        "option_type": option_type,
        "trigger_time": trig_time,
        "trigger_spot": round(chosen["c"], 2),
        "trigger_level": trigger_level,
        "spot_sl": spot_sl,
        "confirm_note": " | ".join(confirms),
    }


# ---------------------------------------------------------------------------
# Strike Selection, NSE Option Chain & Black-Scholes Fallback
# ---------------------------------------------------------------------------

def select_strike(spot, option_type="CE", mode="atm"):
    """Round Nifty spot to nearest 50 strike (ATM) or 1-strike ITM."""
    atm = int(round(spot / STRIKE_STEP) * STRIKE_STEP)
    if mode == "itm1":
        return atm - STRIKE_STEP if option_type == "CE" else atm + STRIKE_STEP
    return atm


def next_nifty_expiry(ref_date=None):
    """Compute nearest Nifty 50 weekly expiry (Tuesday, shifted back for NSE holidays)."""
    d = ref_date or now_ist().date()
    # Tuesday == weekday 1
    days_ahead = (1 - d.weekday()) % 7
    exp = d + datetime.timedelta(days=days_ahead)
    if days_ahead == 0 and now_ist().time() >= MARKET_CLOSE:
        exp += datetime.timedelta(days=7)
    while exp in NSE_HOLIDAYS_2026 or exp.weekday() >= 5:
        exp -= datetime.timedelta(days=1)
    return exp


def _norm_cdf(x):
    """Standard normal cumulative distribution function."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def black_scholes_price_delta(spot, strike, t_years, r, sigma, option_type="CE"):
    """Return (price, delta) via Black-Scholes European option formula."""
    if t_years <= 0 or sigma <= 0:
        intrinsic = max(0.0, spot - strike) if option_type == "CE" else max(0.0, strike - spot)
        delta = (1.0 if spot > strike else 0.0) if option_type == "CE" else (-1.0 if spot < strike else 0.0)
        return max(0.05, round(intrinsic, 2)), delta

    sqrt_t = math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * t_years) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    if option_type == "CE":
        px = spot * _norm_cdf(d1) - strike * math.exp(-r * t_years) * _norm_cdf(d2)
        delta = _norm_cdf(d1)
    else:
        px = strike * math.exp(-r * t_years) * _norm_cdf(-d2) - spot * _norm_cdf(-d1)
        delta = _norm_cdf(d1) - 1.0
    return max(0.05, round(px, 2)), round(delta, 4)


def parse_nse_expiry_date(expiry_str):
    """Parse NSE expiry string like '08-Dec-2026' or '2026-12-08'."""
    for fmt in ("%d-%b-%Y", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(expiry_str, fmt).date()
        except ValueError:
            pass
    return next_nifty_expiry()


def fetch_nse_option_chain(strike, option_type, preferred_expiry=None):
    """Attempt live NSE Option Chain fetch with session cookie warmup."""
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "application/json,text/html,*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    opener.open(urllib.request.Request("https://www.nseindia.com", headers=headers), timeout=10).read()
    req = urllib.request.Request(
        "https://www.nseindia.com/api/option-chain-indices?symbol=NIFTY",
        headers={**headers, "Referer": "https://www.nseindia.com/option-chain"},
    )
    with opener.open(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))

    records = data.get("records") or {}
    expiries = records.get("expiryDates") or []
    expiry = preferred_expiry or (expiries[0] if expiries else None)
    rows = records.get("data") or []
    for row in rows:
        if int(row.get("strikePrice") or 0) != int(strike):
            continue
        if expiry and row.get("expiryDate") != expiry:
            continue
        leg = row.get(option_type)
        if isinstance(leg, dict) and leg.get("lastPrice"):
            return {
                "expiry": row.get("expiryDate") or expiry,
                "strike": int(strike),
                "option_type": option_type,
                "ltp": float(leg["lastPrice"]),
                "iv": float(leg.get("impliedVolatility") or 0.0),
                "oi": int(leg.get("openInterest") or 0),
                "source": "LIVE NSE Option Chain",
            }
    raise OptionsError("Matching strike not found in NSE Option Chain payload.")


def fetch_option_quote(spot, strike, option_type, expiry_override=None, premium_override=None):
    """Fetch live NSE Option Chain quote, falling back cleanly to Black-Scholes via ^INDIAVIX."""
    exp_date = parse_nse_expiry_date(expiry_override) if expiry_override else next_nifty_expiry()
    expiry_label = exp_date.strftime("%d-%b-%Y")

    now = now_ist()
    exp_close = datetime.datetime.combine(exp_date, MARKET_CLOSE, tzinfo=IST)
    secs_left = max(1800.0, (exp_close - now).total_seconds())
    t_years = secs_left / (365.0 * 24.0 * 3600.0)

    if premium_override is not None:
        vix = fetch_india_vix()
        _, delta = black_scholes_price_delta(spot, strike, t_years, RISK_FREE_RATE, vix / 100.0, option_type)
        return {
            "expiry": expiry_label,
            "strike": int(strike),
            "option_type": option_type,
            "ltp": round_option_tick(float(premium_override), "nearest"),
            "iv": vix,
            "oi": None,
            "delta": delta,
            "source": "MANUAL PREMIUM OVERRIDE",
        }

    try:
        live = fetch_nse_option_chain(strike, option_type, preferred_expiry=expiry_override)
        iv = live["iv"] if live["iv"] > 0 else fetch_india_vix()
        _, delta = black_scholes_price_delta(spot, strike, t_years, RISK_FREE_RATE, iv / 100.0, option_type)
        live["delta"] = delta
        return live
    except Exception as exc:
        vix = fetch_india_vix()
        bs_px, delta = black_scholes_price_delta(spot, strike, t_years, RISK_FREE_RATE, vix / 100.0, option_type)
        return {
            "expiry": expiry_label,
            "strike": int(strike),
            "option_type": option_type,
            "ltp": round_option_tick(bs_px, "nearest"),
            "iv": vix,
            "oi": None,
            "delta": delta,
            "source": f"Black-Scholes Fallback (NSE blocked: {exc}; VIX {vix:.2f}%)",
        }


# ---------------------------------------------------------------------------
# Option Tick Rounding, F&O Charges & Risk Sizing
# ---------------------------------------------------------------------------

def round_option_tick(price, direction="nearest"):
    """Round option premium to valid ₹0.05 NSE option tick."""
    if direction == "down":
        val = math.floor(price / OPTION_TICK + 1e-9) * OPTION_TICK
    elif direction == "up":
        val = math.ceil(price / OPTION_TICK - 1e-9) * OPTION_TICK
    else:
        val = round(price / OPTION_TICK) * OPTION_TICK
    return max(OPTION_TICK, round(val, 2))


def calculate_fno_leg_charges(turnover, side):
    """Calculate single-leg F&O Options charges (Zerodha / NSE F&O schedule)."""
    brokerage = 20.0
    exchange_txn = turnover * 0.0003503   # 0.03503%
    sebi_fee = turnover * 0.000001        # 0.0001%
    if side.upper() == "BUY":
        stt = 0.0
        stamp_duty = turnover * 0.00003   # 0.003%
    else:
        stt = turnover * 0.001            # 0.1% on sell value
        stamp_duty = 0.0
    gst = (brokerage + exchange_txn + sebi_fee) * 0.18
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


def calculate_fno_round_trip_charges(entry_price, exit_price, qty):
    """Calculate exact buy-side + sell-side F&O options charges."""
    buy_leg = calculate_fno_leg_charges(entry_price * qty, "BUY")
    sell_leg = calculate_fno_leg_charges(exit_price * qty, "SELL")
    return {
        "buy_charges": round(buy_leg["total"], 2),
        "sell_charges": round(sell_leg["total"], 2),
        "total": round(buy_leg["total"] + sell_leg["total"], 2),
        "brokerage": round(buy_leg["brokerage"] + sell_leg["brokerage"], 2),
        "stt": round(buy_leg["stt"] + sell_leg["stt"], 2),
        "exchange_txn": round(buy_leg["exchange_txn"] + sell_leg["exchange_txn"], 2),
        "sebi_fee": round(buy_leg["sebi_fee"] + sell_leg["sebi_fee"], 2),
        "stamp_duty": round(buy_leg["stamp_duty"] + sell_leg["stamp_duty"], 2),
        "gst": round(buy_leg["gst"] + sell_leg["gst"], 2),
    }


def size_option_trade(entry_px, delta, spot_move_sl, cfg, lot_size=DEFAULT_LOT_SIZE, custom_sl=None, custom_target=None, custom_lots=None):
    """Compute Option SL (₹0.05 tick), 1:2 RR Target, affordable lots, charges, net max loss & profit."""
    capital = float(cfg.get("capital_inr", 200000.0))
    max_loss = float(cfg.get("max_loss_per_trade_inr", 2000.0))
    entry = round_option_tick(entry_px, "nearest")

    if custom_sl is not None:
        stop = round_option_tick(custom_sl, "down")
    else:
        abs_delta = max(0.35, min(0.75, abs(float(delta or 0.50))))
        if spot_move_sl and spot_move_sl > 0:
            raw_sl_pts = spot_move_sl * abs_delta
        else:
            raw_sl_pts = entry * 0.25
        # Keep option SL practical (20% to 30% of premium, and fit 1 lot inside max_loss if possible)
        min_pts = entry * 0.18
        max_pts = entry * 0.30
        sl_pts = max(min_pts, min(max_pts, raw_sl_pts))
        est_1lot_chg = calculate_fno_round_trip_charges(entry, max(OPTION_TICK, entry - sl_pts), lot_size)["total"]
        affordable_pts = (max_loss - est_1lot_chg) / lot_size
        if 0 < affordable_pts < sl_pts and affordable_pts >= entry * 0.15:
            sl_pts = affordable_pts
        stop = round_option_tick(max(OPTION_TICK, entry - sl_pts), "down")

    risk_per_unit = round(entry - stop, 2)
    if risk_per_unit <= 0:
        raise OptionsError(f"Option SL (₹{stop:.2f}) must be strictly below entry (₹{entry:.2f}).")

    if custom_target is not None:
        target = round_option_tick(custom_target, "up")
    else:
        target = round_option_tick(entry + 2.0 * risk_per_unit, "up")
    if target <= entry:
        raise OptionsError(f"Option target (₹{target:.2f}) must be strictly above entry (₹{entry:.2f}).")

    est_1lot_chg_sl = calculate_fno_round_trip_charges(entry, stop, lot_size)["total"]
    risk_per_lot_net = risk_per_unit * lot_size + est_1lot_chg_sl
    lots_by_risk = int(max_loss // (risk_per_unit * lot_size))
    lots_by_cap = int(capital // (entry * lot_size))

    if custom_lots is not None:
        lots = int(custom_lots)
    else:
        lots = min(lots_by_risk, lots_by_cap)
        if lots > 0:
            # Ensure net risk including charges stays within max_loss_per_trade_inr
            while lots > 0:
                q_try = lots * lot_size
                chg_try = calculate_fno_round_trip_charges(entry, stop, q_try)["total"]
                if (risk_per_unit * q_try + chg_try) <= max_loss:
                    break
                lots -= 1
            if lots == 0 and lots_by_cap >= 1 and risk_per_lot_net <= max_loss * 1.05:
                lots = 1

    qty = lots * lot_size
    if qty <= 0:
        raise OptionsError(
            f"0 affordable lots (1 lot net risk at SL ₹{stop:.2f} is ₹{risk_per_lot_net:,.2f} vs max_loss ₹{max_loss:,.2f})."
        )

    cap_req = round(entry * qty, 2)
    chg_entry = calculate_fno_round_trip_charges(entry, entry, qty)
    chg_sl = calculate_fno_round_trip_charges(entry, stop, qty)
    chg_tgt = calculate_fno_round_trip_charges(entry, target, qty)

    expected_max_loss_net = round((entry - stop) * qty + chg_sl["total"], 2)
    expected_profit_net = round((target - entry) * qty - chg_tgt["total"], 2)
    rr = round((target - entry) / risk_per_unit, 2)

    return {
        "entry": entry,
        "stop": stop,
        "target": target,
        "lots": lots,
        "lot_size": lot_size,
        "qty": qty,
        "capital_required": cap_req,
        "buy_charges": chg_entry["buy_charges"],
        "est_charges_rt": chg_entry["total"],
        "charges_at_sl": chg_sl["total"],
        "charges_at_target": chg_tgt["total"],
        "expected_max_loss_net": expected_max_loss_net,
        "expected_profit_net": expected_profit_net,
        "rr": rr,
    }


# ---------------------------------------------------------------------------
# SQLite Ledger (options_paper_trades.db)
# ---------------------------------------------------------------------------

def get_db(db_path=DB_PATH):
    """Open options SQLite database and ensure option_trades table exists."""
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS option_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            expiry TEXT NOT NULL,
            strike INTEGER NOT NULL,
            option_type TEXT NOT NULL,
            lots INTEGER NOT NULL,
            lot_size INTEGER NOT NULL,
            qty INTEGER NOT NULL,
            entry_price REAL NOT NULL,
            stop_price REAL NOT NULL,
            target_price REAL NOT NULL,
            exit_price REAL,
            spot_at_entry REAL,
            spot_trigger REAL,
            spot_sl REAL,
            delta_est REAL,
            iv_est REAL,
            premium_source TEXT,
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
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(option_trades)").fetchall()}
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
            conn.execute(f"ALTER TABLE option_trades ADD COLUMN {col} {col_type}")
    conn.commit()
    return conn


def daily_loss_status(conn, today_str, cfg):
    """Compute today's realized option losses, open option risk, and remaining budget."""
    max_daily = float(cfg.get("max_daily_loss_inr", 4000.0))
    closed_rows = conn.execute(
        "SELECT net_pnl FROM option_trades WHERE trade_date = ? AND status = 'CLOSED'",
        (today_str,),
    ).fetchall()
    open_rows = conn.execute(
        "SELECT risk_inr, entry_price, qty FROM option_trades WHERE status = 'OPEN'"
    ).fetchall()

    realized_net = round(sum(float(r["net_pnl"] or 0.0) for r in closed_rows), 2)
    realized_loss = round(max(0.0, -realized_net), 2)
    open_risk = round(sum(float(r["risk_inr"] or 0.0) for r in open_rows), 2)
    open_capital = round(sum(float(r["entry_price"]) * int(r["qty"]) for r in open_rows), 2)
    committed_risk = round(realized_loss + open_risk, 2)
    remaining_risk = round(max_daily - committed_risk, 2)

    return {
        "max_daily_loss_inr": max_daily,
        "realized_net_pnl": realized_net,
        "realized_loss": realized_loss,
        "open_risk": open_risk,
        "open_capital": open_capital,
        "committed_risk": committed_risk,
        "remaining_risk": remaining_risk,
        "breached": realized_loss >= max_daily,
    }


# ---------------------------------------------------------------------------
# Trade Card Rendering & Commands
# ---------------------------------------------------------------------------

def build_signal_bundle(cfg, strike_mode="atm", lot_size=None, strike_override=None, expiry_override=None, premium_override=None):
    """Fetch Nifty 50 spot + ORB signal + option quote + sized trade card."""
    st = market_status(cfg)
    nsei = fetch_nsei_data(rng="5d", interval="5m")
    orb = analyze_nifty_orb(nsei, st)
    lots_unit = int(lot_size or cfg.get("nifty_lot_size") or DEFAULT_LOT_SIZE)

    bundle = {"market": st, "orb": orb, "quote": None, "sized": None}
    if orb["option_type"]:
        opt_type = orb["option_type"]
        strike = int(strike_override) if strike_override else select_strike(orb["spot"], opt_type, mode=strike_mode)
        quote = fetch_option_quote(
            orb["spot"], strike, opt_type,
            expiry_override=expiry_override, premium_override=premium_override,
        )
        spot_move_sl = abs(orb["spot"] - orb["spot_sl"]) if orb.get("spot_sl") else None
        sized = size_option_trade(
            quote["ltp"], quote["delta"], spot_move_sl, cfg, lot_size=lots_unit
        )
        bundle["quote"] = quote
        bundle["sized"] = sized
    return bundle


def print_trade_card(bundle):
    """Print structured Nifty 50 Options signal and trade card."""
    st = bundle["market"]
    orb = bundle["orb"]
    quote = bundle["quote"]
    sized = bundle["sized"]

    print(f"\n{'='*68}")
    print(f"  NIFTY 50 INDEX OPTIONS ENGINE — {st['now'].strftime('%a %d %b %Y %H:%M IST')}")
    print(f"  Market: {st['reason']}")
    print(f"{'='*68}")
    chg = ""
    if orb.get("prev_close"):
        pct = 100.0 * (orb["spot"] / orb["prev_close"] - 1.0)
        chg = f" ({pct:+.2f}% vs prev close {orb['prev_close']:,.2f})"
    print(f"  Nifty Spot (^NSEI): {orb['spot']:,.2f}{chg}  [Session {orb['session_date']}]")
    print(f"  Opening Range (09:15–09:30): High {orb['or_high']:,.2f} | Low {orb['or_low']:,.2f} | Mid {orb['or_mid']:,.2f}")
    ema_txt = f"{orb['ema20']:,.2f}" if orb.get("ema20") else "N/A"
    vwap_txt = f"{orb['vwap']:,.2f}" if orb.get("vwap") else "N/A (index volume=0)"
    print(f"  Indicators:         EMA-20 {ema_txt} | VWAP {vwap_txt}")
    print(f"  Signal Status:      {orb['status']} — {orb['confirm_note']}")

    if not quote or not sized:
        print(f"  Bullish Trigger:    5m Close > {orb['or_high']:,.2f}  => BUY ATM CE")
        print(f"  Bearish Trigger:    5m Close < {orb['or_low']:,.2f}  => BUY ATM PE")
        print(f"  Cutoffs:            No new entries after {st['no_entries_after']} IST | Flat by {st['flat_by']} IST")
        print(f"{'='*68}\n")
        return

    print(f"{'─'*68}")
    print(f"  SIGNAL: BUY NIFTY {quote['expiry']} {quote['strike']} {quote['option_type']}")
    print(f"  Source:             {quote['source']}")
    if quote.get("oi") is not None:
        print(f"  Option Metrics:     IV {quote['iv']:.2f}% | OI {quote['oi']:,} | Delta {quote['delta']:+.2f}")
    else:
        print(f"  Option Metrics:     IV {quote['iv']:.2f}% | Delta {quote['delta']:+.2f}")
    print(f"  Nifty Spot Trigger: {orb['trigger_level']:,.2f} (Triggered {orb['trigger_time']} @ Spot {orb['trigger_spot']:,.2f})")
    print(f"  Spot Invalidation:  {orb['spot_sl']:,.2f} (OR Midpoint)")
    print(f"  Option Entry Price: ₹{sized['entry']:,.2f}")
    print(f"  Option Stop-Loss:   ₹{sized['stop']:,.2f} (-{100*(sized['entry']-sized['stop'])/sized['entry']:.1f}%)")
    print(f"  Option Target Exit: ₹{sized['target']:,.2f} (+{100*(sized['target']-sized['entry'])/sized['entry']:.1f}%)")
    print(f"  Time Exit:          {st['flat_by']} IST (Square-Off)")
    print(f"  Position Size:      {sized['lots']} lot(s) x {sized['lot_size']} = {sized['qty']} qty")
    print(f"  Capital Required:   ₹{sized['capital_required']:,.2f}")
    print(f"  Est. R/T Charges:   ₹{sized['est_charges_rt']:,.2f} (SL exit chg ₹{sized['charges_at_sl']:.2f} | TGT exit chg ₹{sized['charges_at_target']:.2f})")
    print(f"  Expected Max Loss:  ₹{sized['expected_max_loss_net']:,.2f} (Net after charges)")
    print(f"  Expected Profit:    ₹{sized['expected_profit_net']:,.2f} (Net at target) | Risk:Reward 1:{sized['rr']:.2f}")
    print(f"{'='*68}\n")


def cmd_signal(cfg, args):
    """Run --signal command."""
    bundle = build_signal_bundle(
        cfg,
        strike_mode=args.strike_mode,
        lot_size=args.lot_size,
        strike_override=args.strike,
        expiry_override=args.expiry,
        premium_override=args.premium,
    )
    if args.json:
        out = {
            "market": {k: (v.isoformat() if isinstance(v, datetime.datetime) else v) for k, v in bundle["market"].items()},
            "orb": bundle["orb"],
            "quote": bundle["quote"],
            "sized": bundle["sized"],
        }
        print(json.dumps(out, indent=2))
    else:
        print_trade_card(bundle)
    log_event(f"SIGNAL status={bundle['orb']['status']} spot={bundle['orb']['spot']} type={bundle['orb']['option_type']}")
    return 0


def cmd_trade(cfg, args):
    """Enter an option paper trade (auto from triggered signal, or manual 6-arg mode)."""
    st = market_status(cfg)
    if not args.force:
        if not st["open"]:
            raise OptionsError(f"Cannot enter option trade: {st['reason']}. (Use --force for after-hours testing.)")
        if st["past_cutoff"]:
            raise OptionsError(
                f"Cannot open new trade after entry cutoff {st['no_entries_after']} IST "
                f"(current {st['now'].strftime('%H:%M IST')})."
            )

    lots_unit = int(args.lot_size or cfg.get("nifty_lot_size") or DEFAULT_LOT_SIZE)
    trade_args = args.trade

    if len(trade_args) == 0:
        bundle = build_signal_bundle(
            cfg,
            strike_mode=args.strike_mode,
            lot_size=lots_unit,
            strike_override=args.strike,
            expiry_override=args.expiry,
            premium_override=args.premium,
        )
        print_trade_card(bundle)
        orb = bundle["orb"]
        if orb["status"] != "TRIGGERED":
            raise OptionsError(f"Auto --trade skipped: signal status is {orb['status']}, not TRIGGERED.")
        q = bundle["quote"]
        s = bundle["sized"]
        expiry = q["expiry"]
        strike = q["strike"]
        opt_type = q["option_type"]
        spot_entry = orb["spot"]
        spot_trig = orb["trigger_level"]
        spot_sl = orb["spot_sl"]
        delta_est = q["delta"]
        iv_est = q["iv"]
        source = q["source"]
    elif len(trade_args) == 6:
        strike_s, opt_type_s, entry_s, sl_s, tgt_s, lots_s = trade_args
        strike = int(strike_s)
        opt_type = opt_type_s.upper()
        if opt_type not in ("CE", "PE"):
            raise OptionsError(f"Option type must be CE or PE, got {opt_type_s!r}.")
        expiry = args.expiry or next_nifty_expiry().strftime("%d-%b-%Y")
        nsei = fetch_nsei_data(rng="1d", interval="5m")
        spot_entry = nsei["spot"]
        spot_trig = spot_entry
        spot_sl = None
        iv_est = fetch_india_vix()
        delta_est = 0.50 if opt_type == "CE" else -0.50
        source = "MANUAL ENTRY"
        s = size_option_trade(
            float(entry_s), delta_est, None, cfg, lot_size=lots_unit,
            custom_sl=float(sl_s), custom_target=float(tgt_s), custom_lots=int(lots_s),
        )
    else:
        raise OptionsError("Use --trade (auto) OR --trade STRIKE CE|PE ENTRY SL TARGET LOTS (6 values).")

    conn = get_db()
    try:
        guard = daily_loss_status(conn, st["today"], cfg)
        if guard["breached"]:
            raise OptionsError(
                f"DAILY LOSS GUARD BLOCKED: realized loss ₹{guard['realized_loss']:,.2f} >= "
                f"max_daily_loss_inr ₹{guard['max_daily_loss_inr']:,.2f}."
            )
        if guard["committed_risk"] + s["expected_max_loss_net"] > guard["max_daily_loss_inr"]:
            raise OptionsError(
                f"DAILY LOSS GUARD BLOCKED: committed risk ₹{guard['committed_risk']:,.2f} + "
                f"new risk ₹{s['expected_max_loss_net']:,.2f} > limit ₹{guard['max_daily_loss_inr']:,.2f}."
            )
        capital = float(cfg.get("capital_inr", 200000.0))
        if guard["open_capital"] + s["capital_required"] > capital:
            raise OptionsError(
                f"CAPITAL GUARD BLOCKED: open option capital ₹{guard['open_capital']:,.2f} + "
                f"required ₹{s['capital_required']:,.2f} > capital_inr ₹{capital:,.2f}."
            )

        opened_at = st["now"].strftime("%Y-%m-%d %H:%M:%S IST")
        cur = conn.execute(
            """
            INSERT INTO option_trades (
                expiry, strike, option_type, lots, lot_size, qty,
                entry_price, stop_price, target_price,
                spot_at_entry, spot_trigger, spot_sl, delta_est, iv_est, premium_source,
                status, buy_charges, total_charges, risk_inr, opened_at, trade_date, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?)
            """,
            (
                expiry, strike, opt_type, s["lots"], s["lot_size"], s["qty"],
                s["entry"], s["stop"], s["target"],
                spot_entry, spot_trig, spot_sl, delta_est, iv_est, source,
                s["buy_charges"], s["buy_charges"], s["expected_max_loss_net"],
                opened_at, st["today"], args.notes or "",
            ),
        )
        conn.commit()
        tid = cur.lastrowid
    finally:
        conn.close()

    msg = (
        f"PAPER OPTION BUY #{tid}: NIFTY {expiry} {strike} {opt_type} | "
        f"{s['lots']} lot(s) ({s['qty']} qty) @ ₹{s['entry']:.2f} | "
        f"SL ₹{s['stop']:.2f} | Target ₹{s['target']:.2f} | Max Loss ₹{s['expected_max_loss_net']:.2f}"
    )
    print(f"\n  {msg}\n  Mode: PAPER ONLY — logged to {DB_PATH}\n")
    log_event(msg)
    send_telegram(cfg, msg)
    return 0


def close_option_trade_row(conn, row, exit_price, reason, now_dt=None):
    """Close an OPEN option_trades row with exact F&O sell charges and net P&L."""
    dt = now_dt or now_ist()
    exit_r = round_option_tick(float(exit_price), "nearest")
    qty = int(row["qty"])
    entry_p = float(row["entry_price"])

    rt = calculate_fno_round_trip_charges(entry_p, exit_r, qty)
    buy_chg = float(row["buy_charges"]) if float(row["buy_charges"]) > 0 else rt["buy_charges"]
    sell_chg = rt["sell_charges"]
    total_chg = round(buy_chg + sell_chg, 2)
    gross_pnl = round((exit_r - entry_p) * qty, 2)
    net_pnl = round(gross_pnl - total_chg, 2)
    closed_at = dt.strftime("%Y-%m-%d %H:%M:%S IST")

    conn.execute(
        """
        UPDATE option_trades
        SET exit_price = ?, status = 'CLOSED', exit_reason = ?,
            buy_charges = ?, sell_charges = ?, total_charges = ?,
            gross_pnl = ?, net_pnl = ?, closed_at = ?
        WHERE id = ?
        """,
        (exit_r, reason, buy_chg, sell_chg, total_chg, gross_pnl, net_pnl, closed_at, row["id"]),
    )
    conn.commit()
    return {
        "id": row["id"], "expiry": row["expiry"], "strike": row["strike"],
        "option_type": row["option_type"], "qty": qty, "entry_price": entry_p,
        "exit_price": exit_r, "reason": reason, "total_charges": total_chg,
        "gross_pnl": gross_pnl, "net_pnl": net_pnl, "closed_at": closed_at,
    }


def cmd_close(cfg, args):
    """Close an open option trade by ID at the given exit premium."""
    tid_s, px_s = args.close
    tid, exit_px = int(tid_s), float(px_s)
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM option_trades WHERE id = ?", (tid,)).fetchone()
        if not row:
            raise OptionsError(f"Option trade #{tid} not found in {DB_PATH}.")
        if row["status"] != "OPEN":
            raise OptionsError(f"Option trade #{tid} is already CLOSED.")
        res = close_option_trade_row(conn, row, exit_px, args.reason)
    finally:
        conn.close()

    msg = (
        f"CLOSED OPTION #{res['id']} NIFTY {res['expiry']} {res['strike']} {res['option_type']} [{res['reason']}]: "
        f"₹{res['entry_price']:.2f} -> ₹{res['exit_price']:.2f} | "
        f"Gross ₹{res['gross_pnl']:+,.2f} | F&O Chg ₹{res['total_charges']:.2f} | Net ₹{res['net_pnl']:+,.2f}"
    )
    print(f"\n  {msg}\n")
    log_event(msg)
    send_telegram(cfg, msg)
    return 0


def estimate_live_option_price(row, spot, vix):
    """Fetch live NSE option LTP if accessible, else estimate via Black-Scholes / delta."""
    try:
        q = fetch_nse_option_chain(int(row["strike"]), row["option_type"], preferred_expiry=row["expiry"])
        return q["ltp"], "LIVE NSE"
    except Exception:
        exp_date = parse_nse_expiry_date(row["expiry"])
        exp_close = datetime.datetime.combine(exp_date, MARKET_CLOSE, tzinfo=IST)
        secs_left = max(1800.0, (exp_close - now_ist()).total_seconds())
        t_years = secs_left / (365.0 * 24.0 * 3600.0)
        iv = float(row["iv_est"] or vix or 15.0)
        px, _ = black_scholes_price_delta(spot, int(row["strike"]), t_years, RISK_FREE_RATE, iv / 100.0, row["option_type"])
        return round_option_tick(px, "nearest"), "BS Est."


def check_option_exits_once(cfg):
    """Single exit evaluation pass across all OPEN option trades."""
    st = market_status(cfg)
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM option_trades WHERE status = 'OPEN' ORDER BY id").fetchall()
        if not rows:
            print(f"[{st['now'].strftime('%H:%M:%S IST')}] No OPEN option trades.")
            return 0, 0

        if st["phase"] in ("PRE_OPEN", "WEEKEND", "HOLIDAY"):
            print(f"[{st['now'].strftime('%H:%M:%S IST')}] {st['reason']} — {len(rows)} OPEN trade(s) held until open.")
            return len(rows), 0

        spot = fetch_nsei_data(rng="1d", interval="5m")["spot"]
        vix = fetch_india_vix()
        closed_count = 0

        for r in rows:
            cur_px, px_src = estimate_live_option_price(r, spot, vix)
            stop_p = float(r["stop_price"])
            tgt_p = float(r["target_price"])
            reason = None
            if cur_px <= stop_p:
                reason = "STOP"
            elif cur_px >= tgt_p:
                reason = "TARGET"
            elif st["past_flat_by"] and (st["open"] or st["phase"] == "AFTER_CLOSE"):
                reason = "SQUARE_OFF"

            if reason:
                res = close_option_trade_row(conn, r, cur_px, reason, now_dt=st["now"])
                closed_count += 1
                msg = (
                    f"OPTION EXIT #{res['id']} NIFTY {res['strike']} {res['option_type']} [{reason}] @ ₹{res['exit_price']:.2f} "
                    f"({px_src}) | Net P&L ₹{res['net_pnl']:+,.2f}"
                )
                print(f"  {msg}")
                log_event(msg)
                send_telegram(cfg, msg)
            else:
                qty = int(r["qty"])
                gross = round((cur_px - float(r["entry_price"])) * qty, 2)
                chg = calculate_fno_round_trip_charges(float(r["entry_price"]), cur_px, qty)["total"]
                net = round(gross - chg, 2)
                print(
                    f"  OPEN #{r['id']} NIFTY {r['expiry']} {r['strike']} {r['option_type']}: "
                    f"Entry ₹{r['entry_price']:.2f} | Cur ₹{cur_px:.2f} ({px_src}) | "
                    f"SL ₹{stop_p:.2f} | TGT ₹{tgt_p:.2f} | Est Net ₹{net:+,.2f} (Spot {spot:,.2f})"
                )
        return len(rows) - closed_count, closed_count
    finally:
        conn.close()


def cmd_monitor(cfg, args):
    """Auto-check open option trades every interval (default 60s) until closed or market ends."""
    iv = max(5, int(args.interval))
    print(f"Monitoring Nifty option trades every {iv}s (flat_by {cfg.get('flat_by', '15:10')} IST)...")
    log_event(f"MONITOR started interval={iv}s")
    while True:
        st = market_status(cfg)
        remaining, _ = check_option_exits_once(cfg)
        if args.once or remaining == 0:
            break
        if not st["open"] and st["phase"] in ("AFTER_CLOSE", "WEEKEND", "HOLIDAY"):
            break
        time.sleep(iv)
    return 0


def cmd_pnl(cfg):
    """Render Options P&L dashboard."""
    st = market_status(cfg)
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM option_trades ORDER BY id").fetchall()
        guard = daily_loss_status(conn, st["today"], cfg)
    finally:
        conn.close()

    open_rows = [r for r in rows if r["status"] == "OPEN"]
    closed_rows = [r for r in rows if r["status"] == "CLOSED"]

    spot, vix = None, None
    if open_rows:
        try:
            spot = fetch_nsei_data(rng="1d", interval="5m")["spot"]
            vix = fetch_india_vix()
        except Exception:
            pass

    print(f"\n{'='*74}")
    print(f"  NIFTY 50 OPTIONS PAPER TRADER P&L — {st['now'].strftime('%d %b %Y %H:%M IST')}")
    print(f"  Capital: ₹{float(cfg.get('capital_inr', 200000)):,.2f} | Daily Loss Limit: ₹{guard['max_daily_loss_inr']:,.2f} | Flat by: {st['flat_by']} IST")
    print(f"{'='*74}")

    unrl_net = 0.0
    print(f"\nOPEN OPTION POSITIONS ({len(open_rows)}):")
    if not open_rows:
        print("  (none)")
    for r in open_rows:
        mtm_txt = "Live spot unavailable"
        if spot is not None:
            px, src = estimate_live_option_price(r, spot, vix)
            qty = int(r["qty"])
            gross = (px - float(r["entry_price"])) * qty
            chg = calculate_fno_round_trip_charges(float(r["entry_price"]), px, qty)["total"]
            net = round(gross - chg, 2)
            unrl_net += net
            mtm_txt = f"Cur ₹{px:.2f} ({src}) | Unrl Net ₹{net:+,.2f}"
        print(
            f"  #{r['id']} NIFTY {r['expiry']} {r['strike']} {r['option_type']} "
            f"({r['lots']}L/{r['qty']}Q) | Entry ₹{r['entry_price']:.2f} | "
            f"SL ₹{r['stop_price']:.2f} | TGT ₹{r['target_price']:.2f} | {mtm_txt}"
        )

    real_gross = round(sum(float(r["gross_pnl"] or 0.0) for r in closed_rows), 2)
    real_chg = round(sum(float(r["total_charges"] or 0.0) for r in closed_rows), 2)
    real_net = round(sum(float(r["net_pnl"] or 0.0) for r in closed_rows), 2)
    wins = sum(1 for r in closed_rows if float(r["net_pnl"] or 0.0) > 0)
    win_rate = (100.0 * wins / len(closed_rows)) if closed_rows else 0.0

    print(f"\nCLOSED OPTION TRADES ({len(closed_rows)}):")
    if not closed_rows:
        print("  (none)")
    for r in closed_rows:
        print(
            f"  #{r['id']} NIFTY {r['expiry']} {r['strike']} {r['option_type']} ({r['qty']}Q) | "
            f"₹{r['entry_price']:.2f} -> ₹{r['exit_price']:.2f} [{r['exit_reason']}] | "
            f"Gross ₹{float(r['gross_pnl']):+,.2f} | Chg ₹{float(r['total_charges']):.2f} | Net ₹{float(r['net_pnl']):+,.2f}"
        )

    print("\nSUMMARY:")
    print(f"  Realized Gross P&L:   ₹{real_gross:+,.2f}")
    print(f"  Total F&O Charges:    ₹{real_chg:,.2f}")
    print(f"  Realized Net P&L:     ₹{real_net:+,.2f} (Win rate: {win_rate:.1f}%)")
    if open_rows and spot is not None:
        print(f"  Unrealized Net P&L:   ₹{unrl_net:+,.2f}")
    print(
        f"  Daily Risk Guard:     Realized loss ₹{guard['realized_loss']:,.2f} + Open risk ₹{guard['open_risk']:,.2f} "
        f"= ₹{guard['committed_risk']:,.2f} / ₹{guard['max_daily_loss_inr']:,.2f} "
        f"(Remaining ₹{guard['remaining_risk']:,.2f})"
    )
    print(f"{'='*74}\n")
    return 0


def build_parser():
    ap = argparse.ArgumentParser(
        description="Nifty 50 Index Options (CE/PE) Signal, Sizing & Paper Trading Engine."
    )
    ap.add_argument("--signal", action="store_true", help="Analyze ^NSEI + Option Chain and output CE/PE trade card")
    ap.add_argument(
        "--trade", nargs="*",
        metavar="ARG",
        help="Auto-enter triggered signal (--trade) OR manual (--trade STRIKE CE|PE ENTRY SL TARGET LOTS)",
    )
    ap.add_argument("--close", nargs=2, metavar=("ID", "EXIT_PRICE"), help="Close option trade ID at EXIT_PRICE")
    ap.add_argument("--reason", default="MANUAL", help="Close reason (default MANUAL)")
    ap.add_argument("--pnl", action="store_true", help="Show Nifty Options P&L dashboard")
    ap.add_argument("--monitor", action="store_true", help="Auto-check open option trades every 60s for exits")
    ap.add_argument("--interval", type=int, default=60, help="Monitor polling interval in seconds (default 60)")
    ap.add_argument("--once", action="store_true", help="Single pass in --monitor")
    ap.add_argument("--strike-mode", choices=("atm", "itm1"), default="atm", help="ATM or 1-strike ITM (default atm)")
    ap.add_argument("--strike", type=int, help="Override option strike price")
    ap.add_argument("--expiry", help="Override option expiry (e.g. 08-Dec-2026)")
    ap.add_argument("--premium", type=float, help="Override live option premium (₹)")
    ap.add_argument("--lot-size", type=int, help=f"Override Nifty lot size (default {DEFAULT_LOT_SIZE})")
    ap.add_argument("--notes", help="Optional notes for --trade")
    ap.add_argument("--force", action="store_true", help="Allow --trade outside market hours/cutoff")
    ap.add_argument("--json", action="store_true", help="JSON output for --signal")
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    cfg = load_config()
    get_db().close()

    try:
        if args.signal:
            return cmd_signal(cfg, args)
        if args.trade is not None:
            return cmd_trade(cfg, args)
        if args.close:
            return cmd_close(cfg, args)
        if args.pnl:
            return cmd_pnl(cfg)
        if args.monitor:
            return cmd_monitor(cfg, args)
        ap.print_help()
        return 0
    except (ValueError, OptionsError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        log_event(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
