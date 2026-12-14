#!/home/dtp202505-u03/nse_trading/.ui_venv/bin/python3
"""
FastAPI Backend Bridge for the NSE Paper Trading Terminal UI
============================================================
Connects the React/Vite trading terminal directly to:
  - /home/dtp202505-u03/nse_trading/nse_nifty_options.py (Options engine + options_paper_trades.db)
  - /home/dtp202505-u03/nse_trading/nse_paper_trader.py  (Equity engine + paper_trades.db)
  - /home/dtp202505-u03/nse_trading/trader/config.json
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import asynccontextmanager
import datetime
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv(*args, **kwargs):
        return False

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

WORKSPACE = os.path.dirname(os.path.abspath(__file__))
if WORKSPACE not in sys.path:
    sys.path.insert(0, WORKSPACE)

load_dotenv(os.path.join(WORKSPACE, ".env"), override=False)

import nse_nifty_options as nno  # noqa: E402
import nse_paper_trader as npt   # noqa: E402
import nse_signal_filters as nsf # noqa: E402
import nse_timemachine as ntm    # noqa: E402
import nse_confluence as nc      # noqa: E402
from angel_feed import get_angel_feed  # noqa: E402

WATCHLIST_PATH = os.path.join(WORKSPACE, "trader", "watchlist.json")
UNIVERSE_PATH = os.path.join(WORKSPACE, "trader", "universe.txt")
NIFTY50_LEADERS = [
    "RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "ICICIBANK.NS", "INFY.NS", "BHARTIARTL.NS",
    "SBIN.NS", "LT.NS", "ITC.NS", "AXISBANK.NS", "KOTAKBANK.NS", "BAJFINANCE.NS",
    "HINDUNILVR.NS", "MARUTI.NS", "M&M.NS", "SUNPHARMA.NS", "TITAN.NS", "ULTRACEMCO.NS",
    "NTPC.NS", "POWERGRID.NS", "ONGC.NS", "COALINDIA.NS", "TATASTEEL.NS", "JSWSTEEL.NS",
    "HINDALCO.NS", "ADANIENT.NS", "ADANIPORTS.NS", "ASIANPAINT.NS", "HCLTECH.NS", "WIPRO.NS",
    "TECHM.NS", "TATAMOTORS.NS", "BAJAJFINSV.NS", "BEL.NS", "HAL.NS", "BHEL.NS",
    "BANKINDIA.NS", "BANKBARODA.NS", "PNB.NS", "CANBK.NS", "TRENT.NS", "INDUSINDBK.NS",
]
EQUITY_FALLBACK_SYMBOLS = NIFTY50_LEADERS[:10]

# Short TTL caches to keep 2s live-tick polling snappy
_IDEAS_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_CACHE_TTL_SEC = 25.0

_VIX_CACHE: Dict[str, Any] = {"ts": 0.0, "val": 15.0}
_VIX_TTL_SEC = 30.0

# Cached Yahoo base candle + prev_close when Angel One supplies sub-second live LTP ticks
_YAHOO_BASE_CACHE: Dict[str, Dict[str, Any]] = {}
_YAHOO_BASE_TTL_SEC = 15.0

# NSE Option Chain cache (avoids retrying HTTP 403 on every 2-3s tick)
_NSE_OC_CACHE: Dict[str, Any] = {"ts": 0.0, "ok": False, "rows": [], "expiries": [], "error": None}
_NSE_OC_TTL_SEC = 45.0


@asynccontextmanager
async def lifespan(app_inst: FastAPI):
    feed = get_angel_feed()
    try:
        feed.start()
    except Exception:
        pass
    try:
        yield
    finally:
        try:
            feed.stop()
        except Exception:
            pass


app = FastAPI(title="NSE Paper Trading Terminal API", version="2.2.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------

class ExecuteTradeRequest(BaseModel):
    mode: str = "options"                      # "options" | "equity"
    symbol: str = "^NSEI"
    strike: Optional[int] = None
    option_type: Optional[str] = None          # "CE" | "PE" | None
    expiry: Optional[str] = None
    order_type: str = "MARKET"                 # "MARKET" | "LIMIT"
    entry_price: Optional[float] = None
    stop_loss: float
    target_price: float
    lots_or_qty: int = 1
    lot_size: Optional[int] = None
    auto_size: bool = True                     # Recalculate lots/qty & 1:2 RR target at live fill price
    recalc_target: bool = True                 # Adjust 1:2 RR target cleanly when MARKET fill shifts
    stop_mode: Optional[str] = "or_mid"
    # Original Idea Snapshot fields stored at execution time for Detail Comparison Modal
    idea_entry_low: Optional[float] = None
    idea_entry_high: Optional[float] = None
    idea_entry_mid: Optional[float] = None
    idea_stop_price: Optional[float] = None
    idea_target_price: Optional[float] = None
    idea_qty: Optional[int] = None
    idea_expected_profit: Optional[float] = None
    idea_expected_loss: Optional[float] = None
    idea_source: Optional[str] = None
    notes: Optional[str] = ""
    force: bool = False
    idea_snapshot: Optional[Dict[str, Any]] = None
    override_ack: bool = False


class CloseTradeRequest(BaseModel):
    id: int
    mode: str = "options"                      # "options" | "equity"
    exit_price: Optional[float] = None
    reason: str = "MANUAL"


class OptionLtpRequest(BaseModel):
    strike: Optional[int] = None
    option_type: Optional[str] = None          # "CE" | "PE"
    expiry: Optional[str] = None
    trade_id: Optional[int] = None
    ltp: float
    source: str = "MANUAL_LTP"


# ---------------------------------------------------------------------------
# Option LTP Feeds & Live Quote Resolution
# ---------------------------------------------------------------------------

def _ensure_ltp_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS option_ltp_feeds (
            contract_key TEXT PRIMARY KEY,
            expiry TEXT NOT NULL,
            strike INTEGER NOT NULL,
            option_type TEXT NOT NULL,
            ltp REAL NOT NULL,
            spot_ref REAL,
            source TEXT NOT NULL DEFAULT 'LIVE LTP',
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def _contract_key(expiry: str, strike: int, opt_type: str) -> str:
    return f"{expiry}|{int(strike)}|{opt_type.upper()}"


def _get_synced_ltp(expiry: str, strike: int, opt_type: str) -> Optional[Dict[str, Any]]:
    conn = nno.get_db()
    try:
        _ensure_ltp_table(conn)
        row = conn.execute(
            "SELECT * FROM option_ltp_feeds WHERE contract_key = ?",
            (_contract_key(expiry, strike, opt_type),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _get_cached_vix() -> float:
    now_ts = time.time()
    if now_ts - _VIX_CACHE["ts"] < _VIX_TTL_SEC:
        return float(_VIX_CACHE["val"])
    feed = get_angel_feed()
    if feed.is_connected():
        aq = feed.get_spot_ltp("^INDIAVIX")
        if aq and aq.get("ltp") and aq["ltp"] > 0:
            vix = float(aq["ltp"])
            _VIX_CACHE["ts"] = now_ts
            _VIX_CACHE["val"] = vix
            return vix
    vix = nno.fetch_india_vix(default_vix=float(_VIX_CACHE["val"] or 15.0))
    _VIX_CACHE["ts"] = now_ts
    _VIX_CACHE["val"] = vix
    return vix


def _fetch_nse_chain_cached(force: bool = False) -> Dict[str, Any]:
    now_ts = time.time()
    if not force and (now_ts - _NSE_OC_CACHE["ts"] < _NSE_OC_TTL_SEC):
        return _NSE_OC_CACHE
    try:
        jar = nno.http.cookiejar.CookieJar()
        opener = nno.urllib.request.build_opener(nno.urllib.request.HTTPCookieProcessor(jar))
        headers = {
            "User-Agent": nno.BROWSER_UA,
            "Accept": "application/json,text/html,*/*",
            "Accept-Language": "en-US,en;q=0.9",
        }
        opener.open(nno.urllib.request.Request("https://www.nseindia.com", headers=headers), timeout=6).read()
        req = nno.urllib.request.Request(
            "https://www.nseindia.com/api/option-chain-indices?symbol=NIFTY",
            headers={**headers, "Referer": "https://www.nseindia.com/option-chain"},
        )
        with opener.open(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        records = data.get("records") or {}
        _NSE_OC_CACHE.update({
            "ts": now_ts,
            "ok": True,
            "rows": records.get("data") or [],
            "expiries": records.get("expiryDates") or [],
            "error": None,
        })
    except Exception as exc:
        _NSE_OC_CACHE.update({
            "ts": now_ts,
            "ok": False,
            "rows": [],
            "expiries": [],
            "error": str(exc),
        })
    return _NSE_OC_CACHE


def _resolve_option_quote(
    spot: float,
    strike: int,
    option_type: str,
    expiry_override: Optional[str] = None,
    iv_hint: Optional[float] = None,
    force_nse: bool = False,
    force_fresh: bool = False,
) -> Dict[str, Any]:
    """
    Resolve option LTP in priority order:
      1. Angel One SmartAPI live LTP (`ANGEL_LIVE`) -> `is_estimated = False`
      2. Manually synced live LTP feed (`option_ltp_feeds`, `MANUAL_LTP`) -> `is_estimated = False`
      3. Live NSE Option Chain (`nseindia.com`, `LIVE NSE`) -> `is_estimated = False`
      4. Black-Scholes via live `^INDIAVIX` (`EST_BS`) -> `is_estimated = True`
    """
    opt_type = option_type.upper()
    exp_date = nno.parse_nse_expiry_date(expiry_override) if expiry_override else nno.next_nifty_expiry()
    canonical_expiry = exp_date.strftime("%d-%b-%Y")
    expiry_label = expiry_override or canonical_expiry

    now = nno.now_ist()
    exp_close = datetime.datetime.combine(exp_date, nno.MARKET_CLOSE, tzinfo=nno.IST)
    secs_left = max(1800.0, (exp_close - now).total_seconds())
    t_years = secs_left / (365.0 * 24.0 * 3600.0)
    vix = float(iv_hint) if (iv_hint and iv_hint > 0) else _get_cached_vix()

    # 1. Angel One SmartAPI Live LTP
    feed = get_angel_feed()
    if feed.is_connected():
        aq = feed.get_option_ltp(int(strike), opt_type, expiry=exp_date, max_age_sec=0.0 if force_fresh else 3.0)
        if aq and aq.get("ltp") and aq["ltp"] > 0:
            _, delta = nno.black_scholes_price_delta(spot, strike, t_years, nno.RISK_FREE_RATE, vix / 100.0, opt_type)
            return {
                "expiry": expiry_label,
                "strike": int(strike),
                "option_type": opt_type,
                "ltp": nno.round_option_tick(float(aq["ltp"]), "nearest"),
                "iv": vix,
                "oi": None,
                "delta": delta,
                "source": "ANGEL_LIVE",
                "source_detail": f"Angel SmartAPI ({aq.get('tradingsymbol')} · {aq.get('source')} · {aq.get('updated_ist')})",
                "is_estimated": False,
                "synced_at": aq.get("updated_ist"),
            }

    # 2. Check manually synced live LTP feed
    synced = _get_synced_ltp(expiry_label, strike, opt_type)
    if not synced and expiry_label != canonical_expiry:
        synced = _get_synced_ltp(canonical_expiry, strike, opt_type)
    if synced:
        _, delta = nno.black_scholes_price_delta(spot, strike, t_years, nno.RISK_FREE_RATE, vix / 100.0, opt_type)
        raw_src = str(synced.get("source") or "").strip()
        src_label = "MANUAL_LTP" if raw_src in ("", "LIVE LTP", "MANUAL_LTP") else raw_src
        return {
            "expiry": expiry_label,
            "strike": int(strike),
            "option_type": opt_type,
            "ltp": nno.round_option_tick(float(synced["ltp"]), "nearest"),
            "iv": vix,
            "oi": None,
            "delta": delta,
            "source": src_label,
            "source_detail": f"Manual Sync {synced['updated_at']}",
            "is_estimated": False,
            "synced_at": synced["updated_at"],
        }

    # 3. Check live NSE Option Chain (cached 45s)
    oc = _fetch_nse_chain_cached(force=force_nse)
    if oc["ok"]:
        exp_target = expiry_override or (oc["expiries"][0] if oc["expiries"] else expiry_label)
        for row in oc["rows"]:
            if int(row.get("strikePrice") or 0) != int(strike):
                continue
            if exp_target and row.get("expiryDate") != exp_target:
                continue
            leg = row.get(opt_type)
            if isinstance(leg, dict) and leg.get("lastPrice"):
                iv = float(leg.get("impliedVolatility") or vix)
                _, delta = nno.black_scholes_price_delta(spot, strike, t_years, nno.RISK_FREE_RATE, iv / 100.0, opt_type)
                return {
                    "expiry": row.get("expiryDate") or exp_target,
                    "strike": int(strike),
                    "option_type": opt_type,
                    "ltp": nno.round_option_tick(float(leg["lastPrice"]), "nearest"),
                    "iv": iv,
                    "oi": int(leg.get("openInterest") or 0),
                    "delta": delta,
                    "source": "LIVE NSE",
                    "source_detail": "NSE Option Chain",
                    "is_estimated": False,
                    "synced_at": None,
                }

    # 4. Black-Scholes fallback explicitly labeled EST_BS
    bs_px, delta = nno.black_scholes_price_delta(spot, strike, t_years, nno.RISK_FREE_RATE, vix / 100.0, opt_type)
    return {
        "expiry": expiry_label,
        "strike": int(strike),
        "option_type": opt_type,
        "ltp": nno.round_option_tick(bs_px, "nearest"),
        "iv": vix,
        "oi": None,
        "delta": delta,
        "source": "EST_BS",
        "source_detail": f"Black-Scholes (VIX {vix:.2f}%; Angel offline, NSE blocked: {oc.get('error') or 'unavailable'})",
        "is_estimated": True,
        "synced_at": None,
    }


# ---------------------------------------------------------------------------
# Helpers: Combined Risk, Chart Mapping & Logs
# ---------------------------------------------------------------------------

def _combined_risk_summary(cfg: Dict[str, Any], today_str: str) -> Dict[str, Any]:
    """Compute combined daily risk and capital deployed across options + equity DBs."""
    opt_conn = nno.get_db()
    eq_conn = npt.get_db()
    try:
        opt_guard = nno.daily_loss_status(opt_conn, today_str, cfg)
        eq_guard = npt.daily_loss_status(eq_conn, today_str, cfg)
        opt_open = opt_conn.execute("SELECT COUNT(*) FROM option_trades WHERE status = 'OPEN'").fetchone()[0]
        eq_open = eq_conn.execute("SELECT COUNT(*) FROM trades WHERE status = 'OPEN'").fetchone()[0]
    finally:
        opt_conn.close()
        eq_conn.close()

    max_daily = float(cfg.get("max_daily_loss_inr", 4000.0))
    capital = float(cfg.get("capital_inr", 200000.0))

    realized_net = round(opt_guard["realized_net_pnl"] + eq_guard["realized_net_pnl"], 2)
    realized_loss = round(max(0.0, -realized_net), 2)
    open_risk = round(opt_guard["open_risk"] + eq_guard["open_risk"], 2)
    committed_risk = round(realized_loss + open_risk, 2)
    remaining_risk = round(max_daily - committed_risk, 2)
    open_capital = round(opt_guard["open_capital"] + eq_guard["open_exposure"], 2)
    available_capital = round(max(0.0, capital - open_capital), 2)

    return {
        "capital_inr": capital,
        "max_loss_per_trade_inr": float(cfg.get("max_loss_per_trade_inr", 2000.0)),
        "max_daily_loss_inr": max_daily,
        "realized_net_pnl": realized_net,
        "realized_loss": realized_loss,
        "open_risk": open_risk,
        "committed_risk": committed_risk,
        "remaining_risk": remaining_risk,
        "open_capital": open_capital,
        "available_capital": available_capital,
        "breached": realized_loss >= max_daily,
        "options_open_count": int(opt_open),
        "equity_open_count": int(eq_open),
    }


def _normalize_chart_symbol(symbol: str) -> str:
    s = (symbol or "^NSEI").strip().upper()
    if s.startswith("^") or s.endswith((".NS", ".BO")) or "." in s:
        return s
    return s + ".NS"


def _parse_yahoo_candles(data: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    res_list = (data.get("chart") or {}).get("result") or []
    if not res_list:
        return {}, []
    r = res_list[0]
    meta = r.get("meta") or {}
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0] or {}
    stamps = r.get("timestamp") or []
    opens = q.get("open") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []
    vols = q.get("volume") or []

    by_ts: Dict[int, Dict[str, Any]] = {}
    for i, ts in enumerate(stamps):
        c = closes[i] if i < len(closes) else None
        if ts is None or c is None:
            continue
        t_int = int(ts)
        dt_ist = (nno.EPOCH_UTC + datetime.timedelta(seconds=t_int)).astimezone(nno.IST)
        if not (nno.MARKET_OPEN <= dt_ist.time() < nno.MARKET_CLOSE):
            continue
        by_ts[t_int] = {
            "time": t_int,
            "time_ist": dt_ist.strftime("%H:%M"),
            "date": dt_ist.date().isoformat(),
            "open": round(float(opens[i] if i < len(opens) and opens[i] is not None else c), 2),
            "high": round(float(highs[i] if i < len(highs) and highs[i] is not None else c), 2),
            "low": round(float(lows[i] if i < len(lows) and lows[i] is not None else c), 2),
            "close": round(float(c), 2),
            "volume": int(vols[i] if i < len(vols) and vols[i] is not None else 0),
        }
    return meta, [by_ts[t] for t in sorted(by_ts)]


def _fetch_chart_series(symbol: str, interval: str = "5m", rng: str = "1d") -> Dict[str, Any]:
    """Fetch Yahoo Finance OHLCV candles in IST, ensuring non-empty bars & EMA-20 warmup."""
    sym = _normalize_chart_symbol(symbol)
    valid_intervals = {"1m", "5m", "15m"}
    iv = interval if interval in valid_intervals else "5m"
    fetch_rng = "5d" if iv in ("5m", "15m") else (rng if rng in ("1d", "5d") else "1d")
    path = f"/v8/finance/chart/{nno.urllib.parse.quote(sym)}?range={fetch_rng}&interval={iv}"
    data = nno.yahoo_get_json(path)
    meta, all_bars = _parse_yahoo_candles(data)
    if not all_bars and fetch_rng != "5d":
        path = f"/v8/finance/chart/{nno.urllib.parse.quote(sym)}?range=5d&interval={iv}"
        data = nno.yahoo_get_json(path)
        meta, all_bars = _parse_yahoo_candles(data)
    if not all_bars:
        raise nno.OptionsError(f"No regular-session bars found for {sym}.")

    ema_period = 20
    k = 2.0 / (ema_period + 1)
    ema_vals: List[Dict[str, Any]] = []
    running_ema: Optional[float] = None
    closes_list = [b["close"] for b in all_bars]
    for idx, b in enumerate(all_bars):
        if idx < ema_period - 1:
            running_ema = sum(closes_list[: idx + 1]) / (idx + 1)
        elif idx == ema_period - 1:
            running_ema = sum(closes_list[:ema_period]) / ema_period
        else:
            running_ema = (b["close"] * k) + (running_ema * (1.0 - k))
        ema_vals.append({"time": b["time"], "value": round(running_ema, 2)})

    latest_session_date = all_bars[-1]["date"]
    if rng == "1d":
        visible_bars = [b for b in all_bars if b["date"] == latest_session_date]
        visible_times = {b["time"] for b in visible_bars}
        visible_ema = [e for e in ema_vals if e["time"] in visible_times]
    else:
        visible_bars = all_bars
        visible_ema = ema_vals

    latest_bars = [b for b in all_bars if b["date"] == latest_session_date]
    or_bars = [b for b in latest_bars if b["time_ist"] < "09:30"]
    or_high = round(max(b["high"] for b in or_bars), 2) if or_bars else None
    or_low = round(min(b["low"] for b in or_bars), 2) if or_bars else None
    or_mid = round((or_high + or_low) / 2.0, 2) if (or_high is not None and or_low is not None) else None

    last_price = meta.get("regularMarketPrice")
    if last_price is None:
        last_price = visible_bars[-1]["close"]
    prev_close = meta.get("previousClose") or meta.get("chartPreviousClose")

    price_source = "FALLBACK_YAHOO"
    feed = get_angel_feed()
    if feed.is_connected():
        aq = feed.get_spot_ltp(sym)
        if aq and aq.get("ltp") and aq["ltp"] > 0:
            last_price = float(aq["ltp"])
            price_source = "ANGEL_LIVE"
            if visible_bars:
                last_b = dict(visible_bars[-1])
                last_b["close"] = round(last_price, 2)
                last_b["high"] = round(max(last_b["high"], last_price), 2)
                last_b["low"] = round(min(last_b["low"], last_price), 2)
                visible_bars = visible_bars[:-1] + [last_b]

    # Seed fast tick base cache so subsequent 2s ticks do not block on Yahoo
    _YAHOO_BASE_CACHE[f"{sym}|{iv}"] = {
        "ts": time.time(),
        "prev_close": round(float(prev_close), 2) if prev_close is not None else None,
        "latest_candle": dict(visible_bars[-1]) if visible_bars else None,
    }

    return {
        "symbol": sym,
        "interval": iv,
        "range": rng,
        "session_date": latest_session_date,
        "price": round(float(last_price), 2),
        "price_source": price_source,
        "prev_close": round(float(prev_close), 2) if prev_close is not None else None,
        "opening_range": {"high": or_high, "low": or_low, "mid": or_mid, "bars": len(or_bars)},
        "candles": visible_bars,
        "ema20": visible_ema,
        "latest_ema20": ema_ema_last(visible_ema),
    }


def ema_ema_last(ema_vals: List[Dict[str, Any]]) -> Optional[float]:
    return ema_vals[-1]["value"] if ema_vals else None


def _get_yahoo_base_quote(sym: str, iv: str) -> Dict[str, Any]:
    cache_key = f"{sym}|{iv}"
    cached = _YAHOO_BASE_CACHE.get(cache_key)
    now_ts = time.time()
    if cached and (now_ts - cached["ts"]) < _YAHOO_BASE_TTL_SEC and cached.get("latest_candle"):
        return cached

    path = f"/v8/finance/chart/{nno.urllib.parse.quote(sym)}?range=1d&interval={iv}"
    data = nno.yahoo_get_json(path, timeout=8)
    meta, bars = _parse_yahoo_candles(data)
    if not bars:
        path = f"/v8/finance/chart/{nno.urllib.parse.quote(sym)}?range=5d&interval={iv}"
        data = nno.yahoo_get_json(path, timeout=8)
        meta, bars = _parse_yahoo_candles(data)
    if not bars:
        if cached and cached.get("latest_candle"):
            return cached
        raise nno.OptionsError(f"No bars available for {sym}.")
    last_price = meta.get("regularMarketPrice")
    if last_price is None:
        last_price = bars[-1]["close"]
    prev_close = meta.get("previousClose") or meta.get("chartPreviousClose")
    entry = {
        "ts": now_ts,
        "price": round(float(last_price), 2),
        "prev_close": round(float(prev_close), 2) if prev_close is not None else None,
        "latest_candle": bars[-1],
    }
    _YAHOO_BASE_CACHE[cache_key] = entry
    return entry


def _fetch_fast_tick_quote(symbol: str, interval: str = "5m", force_fresh: bool = False) -> Dict[str, Any]:
    """Fast tick resolver: prefers Angel One live tick + cached candle bucket, else Yahoo chart."""
    sym = _normalize_chart_symbol(symbol)
    iv = interval if interval in {"1m", "5m", "15m"} else "5m"
    feed = get_angel_feed()

    if feed.is_connected():
        aq = feed.get_spot_ltp(sym, max_age_sec=0.0 if force_fresh else 3.0)
        if aq and aq.get("ltp") and aq["ltp"] > 0:
            live_px = round(float(aq["ltp"]), 2)
            base_candle = None
            prev_close = None
            cached = _YAHOO_BASE_CACHE.get(f"{sym}|{iv}")
            if cached:
                prev_close = cached.get("prev_close")
                base_candle = cached.get("latest_candle")
            if base_candle is None:
                try:
                    y = _get_yahoo_base_quote(sym, iv)
                    prev_close = y.get("prev_close")
                    base_candle = y.get("latest_candle")
                except Exception:
                    base_candle = None
            updated_candle = None
            if base_candle:
                updated_candle = dict(base_candle)
                updated_candle["close"] = live_px
                updated_candle["high"] = round(max(float(updated_candle["high"]), live_px), 2)
                updated_candle["low"] = round(min(float(updated_candle["low"]), live_px), 2)
            return {
                "symbol": sym,
                "price": live_px,
                "prev_close": prev_close,
                "latest_candle": updated_candle,
                "price_source": "ANGEL_LIVE",
                "tick_updated_ist": aq.get("updated_ist"),
                "tick_age_sec": aq.get("age_sec", 0.0),
            }

    # Uncache fresh fetch when Angel is offline so Yahoo continues polling live
    path = f"/v8/finance/chart/{nno.urllib.parse.quote(sym)}?range=1d&interval={iv}"
    data = nno.yahoo_get_json(path, timeout=8)
    meta, bars = _parse_yahoo_candles(data)
    if not bars:
        path = f"/v8/finance/chart/{nno.urllib.parse.quote(sym)}?range=5d&interval={iv}"
        data = nno.yahoo_get_json(path, timeout=8)
        meta, bars = _parse_yahoo_candles(data)
    if not bars:
        raise nno.OptionsError(f"No bars available for {sym}.")
    last_price = meta.get("regularMarketPrice")
    if last_price is None:
        last_price = bars[-1]["close"]
    prev_close = meta.get("previousClose") or meta.get("chartPreviousClose")
    return {
        "symbol": sym,
        "price": round(float(last_price), 2),
        "prev_close": round(float(prev_close), 2) if prev_close is not None else None,
        "latest_candle": bars[-1],
        "price_source": "FALLBACK_YAHOO",
        "tick_updated_ist": nno.now_ist().strftime("%Y-%m-%d %H:%M:%S IST"),
        "tick_age_sec": None,
    }


def _active_trades_for_chart(symbol: str, spot_price: float, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return active OPEN trades matching the chart symbol (options map onto ^NSEI spot scale)."""
    sym = _normalize_chart_symbol(symbol)
    active: List[Dict[str, Any]] = []

    if sym == "^NSEI":
        conn = nno.get_db()
        try:
            rows = conn.execute("SELECT * FROM option_trades WHERE status = 'OPEN' ORDER BY id").fetchall()
        finally:
            conn.close()

        for r in rows:
            q = _resolve_option_quote(
                spot_price, int(r["strike"]), r["option_type"],
                expiry_override=r["expiry"], iv_hint=r["iv_est"],
            )
            cur_px = q["ltp"]
            qty = int(r["qty"])
            entry_p = float(r["entry_price"])
            stop_p = float(r["stop_price"])
            tgt_p = float(r["target_price"])
            gross = (cur_px - entry_p) * qty
            chg_live = nno.calculate_fno_round_trip_charges(entry_p, cur_px, qty)["total"]
            unrl_net = round(gross - chg_live, 2)

            chg_sl = nno.calculate_fno_round_trip_charges(entry_p, stop_p, qty)["total"]
            chg_tgt = nno.calculate_fno_round_trip_charges(entry_p, tgt_p, qty)["total"]
            exp_max_loss = round((entry_p - stop_p) * qty + chg_sl, 2)
            exp_profit = round((tgt_p - entry_p) * qty - chg_tgt, 2)

            delta = abs(float(r["delta_est"] or q["delta"] or 0.50))
            delta = max(0.25, min(0.85, delta))
            spot_entry = float(r["spot_at_entry"] or spot_price)
            sign = 1.0 if r["option_type"] == "CE" else -1.0
            spot_sl = float(r["spot_sl"]) if r["spot_sl"] else round(spot_entry - sign * ((entry_p - stop_p) / delta), 2)
            spot_tgt = round(spot_entry + sign * ((tgt_p - entry_p) / delta), 2)

            active.append({
                "id": r["id"],
                "mode": "options",
                "contract": f"NIFTY {r['expiry']} {r['strike']} {r['option_type']}",
                "option_type": r["option_type"],
                "strike": r["strike"],
                "expiry": r["expiry"],
                "lots": r["lots"],
                "qty": qty,
                "entry_price": entry_p,
                "stop_loss": stop_p,
                "target_price": tgt_p,
                "live_price": cur_px,
                "price_source": q["source"],
                "price_source_detail": q["source_detail"],
                "is_estimated": q["is_estimated"],
                "spot_live": round(spot_price, 2),
                "spot_entry": round(spot_entry, 2),
                "spot_sl": round(spot_sl, 2),
                "spot_target": round(spot_tgt, 2),
                "chart_entry": round(spot_entry, 2),
                "chart_sl": round(spot_sl, 2),
                "chart_target": round(spot_tgt, 2),
                "chart_scale": "NIFTY SPOT (^NSEI)",
                "expected_max_loss": exp_max_loss,
                "expected_profit": exp_profit,
                "unrealized_net_pnl": unrl_net,
            })
    elif not sym.startswith("^"):
        conn = npt.get_db()
        try:
            rows = conn.execute(
                "SELECT * FROM trades WHERE status = 'OPEN' AND UPPER(symbol) = ? ORDER BY id",
                (sym,),
            ).fetchall()
        finally:
            conn.close()

        eq_src = "ANGEL_LIVE" if (get_angel_feed().is_connected() and get_angel_feed().get_equity_ltp(sym)) else "FALLBACK_YAHOO"
        for r in rows:
            qty = int(r["qty"])
            entry_p = float(r["entry_price"])
            stop_p = float(r["stop_price"])
            tgt_p = float(r["target_price"])
            gross = (spot_price - entry_p) * qty
            chg_live = npt.calculate_round_trip_charges(entry_p, spot_price, qty, cfg)["total"]
            unrl_net = round(gross - chg_live, 2)

            chg_sl = npt.calculate_round_trip_charges(entry_p, stop_p, qty, cfg)["total"]
            chg_tgt = npt.calculate_round_trip_charges(entry_p, tgt_p, qty, cfg)["total"]
            exp_max_loss = round((entry_p - stop_p) * qty + chg_sl, 2)
            exp_profit = round((tgt_p - entry_p) * qty - chg_tgt, 2)

            active.append({
                "id": r["id"],
                "mode": "equity",
                "contract": sym,
                "option_type": None,
                "strike": None,
                "expiry": None,
                "lots": qty,
                "qty": qty,
                "entry_price": entry_p,
                "stop_loss": stop_p,
                "target_price": tgt_p,
                "live_price": spot_price,
                "price_source": eq_src,
                "price_source_detail": "Angel SmartAPI" if eq_src == "ANGEL_LIVE" else "Yahoo chart quote",
                "is_estimated": False,
                "spot_live": round(spot_price, 2),
                "spot_entry": entry_p,
                "spot_sl": stop_p,
                "spot_target": tgt_p,
                "chart_entry": entry_p,
                "chart_sl": stop_p,
                "chart_target": tgt_p,
                "chart_scale": sym,
                "expected_max_loss": exp_max_loss,
                "expected_profit": exp_profit,
                "unrealized_net_pnl": unrl_net,
            })

    return active


def _read_recent_logs(limit: int = 50) -> List[str]:
    lines: List[str] = []
    for fname in ("nifty_options.log", "paper_trader.log"):
        p = os.path.join(nno.LOG_DIR, fname)
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8", errors="replace") as fh:
                    tag = "OPT" if "options" in fname else "EQ"
                    for ln in fh.read().splitlines()[-limit:]:
                        if ln.strip():
                            lines.append(f"[{tag}] {ln}")
            except OSError:
                pass
    lines.sort(key=lambda s: s[6:25] if len(s) > 25 else s, reverse=True)
    return lines[:limit]


GATE_MIN_SCORE = 60


def _gate_flags(snapshot):
    """Soft-gate reasons. These never block a trade; they only trigger a UI confirm and a journal flag."""
    flags = []
    if not isinstance(snapshot, dict):
        return flags
    conf = snapshot.get("confluence") or {}
    tm = snapshot.get("time_machine") or {}
    try:
        if conf.get("score") is not None and float(conf["score"]) < GATE_MIN_SCORE:
            flags.append("LOW_SCORE")
    except (TypeError, ValueError):
        pass
    if str(tm.get("verdict") or "").upper() == "LOW_ODDS":
        flags.append("TM_LOW_ODDS")
    if conf.get("vwap_veto"):
        flags.append("VWAP_VETO")
    return flags


def _save_entry_snapshot(conn, table, trade_id, snapshot, override_ack):
    """Attach confluence/Time-Machine snapshot to an already-inserted trade row.
    Adds the columns lazily (no edits needed in nno / npt modules)."""
    if table not in ("option_trades", "trades") or trade_id is None:
        return
    cur = conn.cursor()
    cols = {r[1] for r in cur.execute(f"PRAGMA table_info({table})").fetchall()}
    for col, ddl in (("entry_snapshot", "TEXT"), ("gate_flags", "TEXT"), ("override_taken", "INTEGER DEFAULT 0")):
        if col not in cols:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    flags = _gate_flags(snapshot)
    override = 1 if (flags and override_ack) else 0
    cur.execute(
        f"UPDATE {table} SET entry_snapshot=?, gate_flags=?, override_taken=? WHERE id=?",
        (json.dumps(snapshot, default=str), json.dumps(flags), override, trade_id),
    )
    conn.commit()


def _is_expiry_today(expiry_str, now_dt) -> bool:
    """Holiday-safe: compare the quote's actual expiry date with today (IST)."""
    if not expiry_str or now_dt is None:
        return False
    try:
        return nno.parse_nse_expiry_date(expiry_str) == now_dt.date()
    except Exception:
        return False


def _stop_alt_meta(entry, delta, spot_move, final_stop, lot_size):
    """Explain whether an option stop was cut tighter than its structural level
    by the max-loss cap in nno.size_option_trade. Mirrors size_option_trade's
    default (non-custom_sl) clamp: delta clamped 0.35-0.75, premium band 18%-30%."""
    entry = float(entry)
    final_stop = float(final_stop)
    abs_delta = max(0.35, min(0.75, abs(float(delta or 0.50))))
    raw_pts = float(spot_move) * abs_delta
    desired_pts = max(entry * 0.18, min(entry * 0.30, raw_pts))
    desired_stop = nno.round_option_tick(max(nno.OPTION_TICK, entry - desired_pts), "down")
    capped = final_stop > desired_stop + 1e-9
    return {
        "stop": round(final_stop, 2),
        "desired_stop": round(desired_stop, 2),
        "capped": bool(capped),
        "desired_risk_inr_1lot": round((entry - desired_stop) * lot_size, 2),
        "final_risk_inr_1lot": round((entry - final_stop) * lot_size, 2),
        "structural_spot_move": round(float(spot_move), 2),
        "effective_spot_move": round((entry - final_stop) / abs_delta, 2),
        "unaffordable": False,
    }


def _make_option_idea(
    idea_id: str,
    status: str,
    opt_type: str,
    spot_ref: float,
    spot_trigger: float,
    spot_sl: float,
    strike_mode: str,
    lot_size: int,
    cfg: Dict[str, Any],
    rationale: str,
    momentum: Optional[Dict[str, Any]] = None,
    settle_info: Optional[Dict[str, Any]] = None,
    spot_stop_info: Optional[Dict[str, Any]] = None,
    raw_bars_5m: Optional[List[Dict[str, Any]]] = None,
    session_date: Optional[str] = None,
    futures_data: Optional[Dict[str, Any]] = None,
    market_snapshot: Optional[Dict[str, Any]] = None,
    now_dt: Optional[datetime.datetime] = None,
    ema20_5m: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    strike = nno.select_strike(spot_ref, opt_type, mode=strike_mode)
    quote = _resolve_option_quote(spot_ref, strike, opt_type)

    min_spot_move = spot_ref * (nsf.MIN_RISK_PCT / 100.0)
    raw_move_ormid = abs(spot_ref - spot_sl) if spot_sl else abs(spot_ref * 0.002)
    spot_move_sl = max(raw_move_ormid, min_spot_move)
    spread_adjusted = spot_move_sl > raw_move_ormid

    try:
        sized = nno.size_option_trade(quote["ltp"], quote["delta"], spot_move_sl, cfg, lot_size=lot_size)
    except nno.OptionsError:
        return None

    # Compute alternative Stop Loss modes (OR Mid / OR Low / ATR-14) mapped to option premium scale
    stop_alts: Dict[str, Any] = {
        "or_mid": sized["stop"],
        "or_low": sized["stop"],
        "atr14": sized["stop"],
    }
    # FIX 2 COMPLETION: per-mode explanation of max-loss capping
    stop_alt_meta: Dict[str, Any] = {
        "or_mid": _stop_alt_meta(sized["entry"], quote["delta"], spot_move_sl, sized["stop"], lot_size),
    }
    spot_atr14 = (spot_stop_info or {}).get("atr14")
    if spot_stop_info:
        alts_spot = spot_stop_info.get("stop_alternatives") or {}
        for mode_k in ("or_low", "atr14"):
            s_spot = alts_spot.get(mode_k)
            if s_spot is not None:
                m_move = max(abs(spot_ref - float(s_spot)), min_spot_move)
                try:
                    if mode_k == "atr14":
                        # FIX 2: ATR-14 gets tighter custom_sl (12%–20% band)
                        # so it stays distinct from OR-Mid (18%–30% band)
                        _atr_delta = max(0.35, min(0.75, abs(float(quote["delta"] or 0.50))))
                        _atr_sl_pts = m_move * _atr_delta
                        _entry_px = quote["ltp"]
                        _atr_sl_pts = max(_entry_px * 0.12, min(_entry_px * 0.20, _atr_sl_pts))
                        _atr_custom_sl = round(_entry_px - _atr_sl_pts, 2)
                        s_alt = nno.size_option_trade(
                            quote["ltp"], quote["delta"], m_move, cfg,
                            lot_size=lot_size, custom_sl=_atr_custom_sl
                        )
                    else:
                        s_alt = nno.size_option_trade(
                            quote["ltp"], quote["delta"], m_move, cfg, lot_size=lot_size
                        )
                    stop_alts[mode_k] = s_alt["stop"]
                    _m = _stop_alt_meta(s_alt["entry"], quote["delta"], m_move, s_alt["stop"], lot_size)
                    if mode_k == "atr14":
                        # atr14 uses custom_sl (no max-loss cap path), so it is never "capped"
                        _m["capped"] = False
                        _m["desired_stop"] = s_alt["stop"]
                        _m["desired_risk_inr_1lot"] = _m["final_risk_inr_1lot"]
                    stop_alt_meta[mode_k] = _m
                except nno.OptionsError:
                    # Mode not affordable: stop_alts keeps the primary stop as placeholder,
                    # so flag it explicitly instead of silently showing a misleading value.
                    _m = _stop_alt_meta(sized["entry"], quote["delta"], m_move, sized["stop"], lot_size)
                    _m["unaffordable"] = True
                    stop_alt_meta[mode_k] = _m

    # 60-Day Time Machine odds based on underlying spot projection
    is_ce = opt_type.upper() == "CE"
    # FIX 1: Use option-trade-implied spot move for Time Machine
    # (not raw OR-Mid distance which inflates odds)
    _abs_delta_tm = max(0.15, abs(float(quote["delta"] or 0.50)))
    _option_risk_pts = round(sized["entry"] - sized["stop"], 2)
    _implied_spot_move = round(_option_risk_pts / _abs_delta_tm, 2)
    spot_tm_stop = (spot_ref - _implied_spot_move) if is_ce else (spot_ref + _implied_spot_move)
    spot_tm_target = (spot_ref + 2.0 * _implied_spot_move) if is_ce else (spot_ref - 2.0 * _implied_spot_move)
    tm = ntm.evaluate_trade_odds(
        "^NSEI",
        entry=spot_ref,
        stop=spot_tm_stop,
        target=spot_tm_target,
        side="buy" if is_ce else "sell",
        stop_mode="or_mid",
        replays=ntm.DEFAULT_UI_REPLAYS,
        basis_label="Nifty Spot (^NSEI) 60d",
    )

    # Audit: expose the spot levels that Time Machine actually tested.
    # Copy first: tm may be a cached dict shared across calls.
    if isinstance(tm, dict):
        tm = dict(tm)
        tm["spot_entry"] = round(float(spot_ref), 2)
        tm["spot_stop"] = round(float(spot_tm_stop), 2)
        tm["spot_target"] = round(float(spot_tm_target), 2)
        tm["implied_spot_move"] = round(float(_implied_spot_move), 2)

    mom = momentum or {"vol_confirmed": False, "vol_flag": "WAIT", "vol_label": "Awaiting Breakout"}
    stl = settle_info or {"settle_ok": True, "data_lag_note": None}

    confluence = nc.evaluate_confluence(
        symbol="^NSEI",
        direction="BULLISH" if is_ce else "BEARISH",
        spot_price=spot_ref,
        spot_stop=spot_tm_stop,
        bars_5m=raw_bars_5m or [],
        session_date=session_date,
        orb_status=status,
        settle_ok=bool(stl.get("settle_ok", True)),
        vol_confirmed=bool(mom.get("vol_confirmed", False)),
        time_machine=tm,
        futures_data=futures_data,
        market_snapshot=market_snapshot,
        now_dt=now_dt,
        spot_trigger=spot_trigger,
        is_expiry_day=_is_expiry_today(quote.get("expiry"), now_dt),
        option_delta=quote.get("delta"),
        ema20_5m=ema20_5m,
    )

    # Compute realistic expected entry band (for Idea Cards + Ticket comparison)
    delta_abs = max(0.3, min(0.8, abs(float(quote["delta"] or 0.5))))
    raw_band = (0.25 * float(spot_atr14) * delta_abs) if spot_atr14 else (sized["entry"] * 0.025)
    min_band = max(1.0, sized["entry"] * 0.02)
    max_band = max(2.5, sized["entry"] * 0.045)
    band = max(min_band, min(max_band, raw_band))
    entry_range_low = max(0.05, nno.round_option_tick(sized["entry"] - band, "down"))
    entry_range_high = nno.round_option_tick(sized["entry"] + band, "up")

    return {
        "id": idea_id,
        "mode": "options",
        "status": status,
        "title": f"BUY NIFTY {quote['expiry']} {quote['strike']} {opt_type}",
        "symbol": "^NSEI",
        "strike": quote["strike"],
        "option_type": opt_type,
        "expiry": quote["expiry"],
        "strike_mode": strike_mode.upper(),
        "spot_price": round(spot_ref, 2),
        "spot_trigger": round(spot_trigger, 2),
        "spot_sl": round(spot_sl, 2),
        "spot_atr14": spot_atr14,
        "entry_price": sized["entry"],
        "entry_range_low": entry_range_low,
        "entry_range_high": entry_range_high,
        "stop_loss": sized["stop"],
        "target_price": sized["target"],
        "stop_mode": "or_mid",
        "stop_alternatives": stop_alts,
        "stop_alt_meta": stop_alt_meta,
        "spread_guard_ok": True,
        "spread_guard_adjusted": spread_adjusted,
        "settle_ok": bool(stl.get("settle_ok", True)),
        "vol_confirmed": bool(mom.get("vol_confirmed", False)),
        "vol_flag": mom.get("vol_flag", "WAIT"),
        "vol_label": mom.get("vol_label", "Momentum check"),
        "time_machine": tm,
        "confluence": confluence,
        "setups": ["orb"],
        "lots": sized["lots"],
        "lot_size": sized["lot_size"],
        "qty": sized["qty"],
        "capital_required": sized["capital_required"],
        "est_charges": sized["est_charges_rt"],
        "expected_max_loss_net": sized["expected_max_loss_net"],
        "expected_profit_net": sized["expected_profit_net"],
        "rr_ratio": sized["rr"],
        "iv": quote["iv"],
        "delta": quote["delta"],
        "oi": quote.get("oi"),
        "source": quote["source"],
        "source_detail": quote["source_detail"],
        "is_estimated": quote["is_estimated"],
        "rationale": rationale,
    }


def _build_options_ideas(cfg: Dict[str, Any], strike_mode: str = "atm") -> Dict[str, Any]:
    st = nno.market_status(cfg)
    nsei = nno.fetch_nsei_data(rng="5d", interval="5m")
    # Apply Bar-Close SETTLE guard before evaluating ORB
    raw_bars = nsei.get("bars") or []
    closed_bars, forming_bar, settle_info = nsf.filter_closed_bars(raw_bars, now_dt=st["now"], interval_sec=300)
    settled_nsei = dict(nsei, bars=closed_bars if closed_bars else raw_bars)
    orb = nno.analyze_nifty_orb(settled_nsei, st)

    feed = get_angel_feed()
    fut_data: Dict[str, Any] = {"available": False}
    mkt_snap: Dict[str, Any] = {"available": False, "quotes": {}}
    if feed.is_connected():
        aq = feed.get_spot_ltp("^NSEI")
        if aq and aq.get("ltp") and aq["ltp"] > 0:
            orb["spot"] = round(float(aq["ltp"]), 2)
        fut_data = feed.get_nifty_futures_intraday(breakout_hhmm=orb.get("trigger_time"))
        mkt_snap = feed.get_confluence_market_snapshot()
    vix = _get_cached_vix()
    lot_size = int(cfg.get("nifty_lot_size") or nno.DEFAULT_LOT_SIZE)

    confirm_note = str(orb.get("confirm_note") or "")
    if fut_data.get("available") and fut_data.get("futures_vwap"):
        fut_lbl = (
            f"Fut VWAP ₹{fut_data['futures_vwap']:,.2f} "
            f"(LTP ₹{fut_data['futures_ltp']:,.2f}"
            + (f", Vol {fut_data['futures_vol_ratio']:.2f}x" if fut_data.get("futures_vol_ratio") else "")
            + ")"
        )
        confirm_note = confirm_note.replace("VWAP N/A (index volume=0)", fut_lbl)

    sess_date = orb.get("session_date")
    sess_closed = [b for b in (closed_bars or raw_bars) if b["dt"].date().isoformat() == sess_date]
    eval_bar = forming_bar
    if sess_closed:
        or_end = datetime.time(9, 30)
        post_or = [b for b in sess_closed if b["dt"].time() >= or_end]
        if orb["option_type"] == "CE":
            eval_bar = next((b for b in post_or if b["c"] > orb["or_high"]), sess_closed[-1])
        elif orb["option_type"] == "PE":
            eval_bar = next((b for b in post_or if b["c"] < orb["or_low"]), sess_closed[-1])
        else:
            eval_bar = sess_closed[-1]

    fut_vol_x = fut_data.get("futures_vol_ratio")
    common_ctx = dict(
        raw_bars_5m=raw_bars,
        session_date=sess_date,
        futures_data=fut_data,
        market_snapshot=mkt_snap,
        now_dt=st["now"],
        ema20_5m=orb.get("ema20"),
    )

    ideas: List[Dict[str, Any]] = []
    if orb["option_type"]:
        opt_type = orb["option_type"]
        side_str = "LONG" if opt_type == "CE" else "SHORT"
        mom_primary = nsf.evaluate_index_momentum(
            eval_bar, orb["spot"], opt_type, ema20=orb.get("ema20"), futures_vol_ratio=fut_vol_x
        )
        spot_stops = nsf.compute_stop_alternatives(
            orb["spot"], orb["or_high"], orb["or_low"], bars=sess_closed, tick=0.05, side=side_str
        )
        display_status = orb["status"]
        if orb["status"] == "TRIGGERED" and not mom_primary["vol_confirmed"]:
            display_status = "WEAK_VOL"
        primary = _make_option_idea(
            f"opt-primary-{opt_type.lower()}",
            display_status,
            opt_type,
            orb["spot"],
            orb["trigger_level"],
            orb["spot_sl"],
            strike_mode,
            lot_size,
            cfg,
            f"ORB {orb['status']} at {orb['trigger_time']} (Spot {orb['trigger_spot']:,.2f}). {confirm_note} | {mom_primary['vol_label']}.",
            momentum=mom_primary,
            settle_info=settle_info,
            spot_stop_info=spot_stops,
            **common_ctx,
        )
        if primary:
            ideas.append(primary)

        alt_mode = "itm1" if strike_mode == "atm" else "atm"
        alt = _make_option_idea(
            f"opt-alt-{alt_mode}",
            "ALT STRIKE",
            opt_type,
            orb["spot"],
            orb["trigger_level"],
            orb["spot_sl"],
            alt_mode,
            lot_size,
            cfg,
            f"Alternate {alt_mode.upper()} strike for the same {opt_type} signal (delta & capital trade-off).",
            momentum=mom_primary,
            settle_info=settle_info,
            spot_stop_info=spot_stops,
            **common_ctx,
        )
        if alt:
            ideas.append(alt)

        counter = "PE" if opt_type == "CE" else "CE"
        counter_trig = orb["or_low"] if counter == "PE" else orb["or_high"]
        mom_counter = nsf.evaluate_index_momentum(
            eval_bar, orb["spot"], counter, ema20=orb.get("ema20"), futures_vol_ratio=fut_vol_x
        )
        spot_stops_counter = nsf.compute_stop_alternatives(
            orb["spot"], orb["or_high"], orb["or_low"], bars=sess_closed, tick=0.05,
            side="LONG" if counter == "CE" else "SHORT",
        )
        c_idea = _make_option_idea(
            f"opt-counter-{counter.lower()}",
            "WATCH",
            counter,
            orb["spot"],
            counter_trig,
            orb["or_mid"],
            strike_mode,
            lot_size,
            cfg,
            f"Reversal hedge setup if Nifty closes {'below OR Low' if counter == 'PE' else 'above OR High'} ({counter_trig:,.2f}).",
            momentum=mom_counter,
            settle_info=settle_info,
            spot_stop_info=spot_stops_counter,
            **common_ctx,
        )
        if c_idea:
            ideas.append(c_idea)
    else:
        ce_mom = nsf.evaluate_index_momentum(
            eval_bar, orb["spot"], "CE", ema20=orb.get("ema20"), futures_vol_ratio=fut_vol_x
        )
        pe_mom = nsf.evaluate_index_momentum(
            eval_bar, orb["spot"], "PE", ema20=orb.get("ema20"), futures_vol_ratio=fut_vol_x
        )
        ce_stops = nsf.compute_stop_alternatives(orb["spot"], orb["or_high"], orb["or_low"], bars=sess_closed, tick=0.05, side="LONG")
        pe_stops = nsf.compute_stop_alternatives(orb["spot"], orb["or_high"], orb["or_low"], bars=sess_closed, tick=0.05, side="SHORT")
        ce_idea = _make_option_idea(
            "opt-watch-ce",
            "WAITING",
            "CE",
            orb["spot"],
            orb["or_high"],
            orb["or_mid"],
            strike_mode,
            lot_size,
            cfg,
            f"Bullish trigger if closed 5m candle > OR High {orb['or_high']:,.2f}; invalidation OR Mid {orb['or_mid']:,.2f}.",
            momentum=ce_mom,
            settle_info=settle_info,
            spot_stop_info=ce_stops,
            **common_ctx,
        )
        pe_idea = _make_option_idea(
            "opt-watch-pe",
            "WAITING",
            "PE",
            orb["spot"],
            orb["or_low"],
            orb["or_mid"],
            strike_mode,
            lot_size,
            cfg,
            f"Bearish trigger if closed 5m candle < OR Low {orb['or_low']:,.2f}; invalidation OR Mid {orb['or_mid']:,.2f}.",
            momentum=pe_mom,
            settle_info=settle_info,
            spot_stop_info=pe_stops,
            **common_ctx,
        )
        for item in (ce_idea, pe_idea):
            if item:
                ideas.append(item)

    bias = "BULLISH (CE)" if orb["option_type"] == "CE" else ("BEARISH (PE)" if orb["option_type"] == "PE" else "RANGE-BOUND")
    ema_note = f"Spot {orb['spot']:,.2f} vs EMA-20 {orb['ema20']:,.2f}" if orb.get("ema20") else f"Spot {orb['spot']:,.2f}"
    fut_note = (
        f" | Fut VWAP {fut_data['futures_vwap']:,.2f} ({'Above' if (fut_data.get('futures_ltp') or 0) >= fut_data['futures_vwap'] else 'Below'})"
        if fut_data.get("available") and fut_data.get("futures_vwap")
        else ""
    )
    summary = (
        f"Nifty 50 is {bias} | {ema_note}{fut_note} | OR 09:15–09:30: {orb['or_low']:,.2f}–{orb['or_high']:,.2f} "
        f"(Mid {orb['or_mid']:,.2f}) | India VIX: {vix:.2f}%"
    )
    return {
        "mode": "options",
        "generated_at": st["now"].strftime("%Y-%m-%d %H:%M:%S IST"),
        "insight": {
            "headline": summary,
            "orb_status": orb["status"],
            "spot": orb["spot"],
            "or_high": orb["or_high"],
            "or_low": orb["or_low"],
            "or_mid": orb["or_mid"],
            "ema20": orb.get("ema20"),
            "vix": vix,
            "futures_symbol": (fut_data.get("futures_contract") or {}).get("tradingsymbol"),
            "futures_ltp": fut_data.get("futures_ltp"),
            "futures_vwap": fut_data.get("futures_vwap"),
            "futures_vol_x": fut_data.get("futures_vol_ratio"),
            "top_pick": ideas[0]["title"] if ideas else "No affordable setup",
        },
        "ideas": ideas,
    }


def _equity_candidate_symbols(limit: int = 120) -> Tuple[List[str], set]:
    """Build liquid NSE candidate list from watchlist hits, Nifty 50 leaders, and universe.txt."""
    syms: List[str] = []
    watchlist_hits = set()
    if os.path.isfile(WATCHLIST_PATH):
        try:
            with open(WATCHLIST_PATH, encoding="utf-8") as fh:
                doc = json.load(fh)
            for h in (doc.get("hits") or [])[:15]:
                s = str(h.get("symbol") or "").upper()
                if s and s not in syms:
                    syms.append(s)
                    watchlist_hits.add(s)
        except (OSError, ValueError):
            pass
    for s in NIFTY50_LEADERS:
        if s not in syms:
            syms.append(s)
    if os.path.isfile(UNIVERSE_PATH):
        try:
            with open(UNIVERSE_PATH, encoding="utf-8") as fh:
                for line in fh:
                    s = line.strip().upper()
                    if s and s.endswith(".NS") and s not in syms:
                        syms.append(s)
                        if len(syms) >= limit:
                            break
        except OSError:
            pass
    return syms[:limit], watchlist_hits


def _fetch_spark_daily_batch(batch: List[str]) -> Dict[str, Dict[str, Any]]:
    path = f"/v7/finance/spark?symbols={nno.urllib.parse.quote(','.join(batch))}&range=3mo&interval=1d"
    doc = npt.yahoo_get_json(path, timeout=10)
    out: Dict[str, Dict[str, Any]] = {}
    for item in ((doc.get("spark") or {}).get("result") or []):
        resp = (item.get("response") or [None])[0]
        if not resp:
            continue
        meta = resp.get("meta") or {}
        sym = str(item.get("symbol") or meta.get("symbol") or "").upper()
        if not sym:
            continue
        q = ((resp.get("indicators") or {}).get("quote") or [{}])[0] or {}
        closes_raw = q.get("close") or []
        vols_raw = q.get("volume") or []
        closes = [float(c) for c in closes_raw if c is not None and c > 0]
        last_bar_vol = next((int(v) for v in reversed(vols_raw) if v is not None), 0)
        price = float(meta.get("regularMarketPrice") or (closes[-1] if closes else 0.0))
        vol = int(meta.get("regularMarketVolume") or last_bar_vol or 0)
        out[sym] = {
            "symbol": sym,
            "price": price,
            "volume": vol,
            "closes": closes,
        }
    return out


def _evaluate_single_equity_idea(
    sym: str,
    daily_tags: List[str],
    rupee_vol: float,
    cfg: Dict[str, Any],
    st: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    try:
        chart = npt.fetch_chart_bars(sym, rng="5d", interval="5m")
    except Exception:
        return None
    bars = chart["bars"]
    if not bars:
        return None

    session_date = st["now"].date() if st["open"] or st["phase"] == "AFTER_CLOSE" else bars[-1]["dt"].date()
    day_bars = [b for b in bars if b["dt"].date() == session_date and npt.MARKET_OPEN <= b["dt"].time() < npt.MARKET_CLOSE]
    if not day_bars:
        session_date = bars[-1]["dt"].date()
        day_bars = [b for b in bars if b["dt"].date() == session_date and npt.MARKET_OPEN <= b["dt"].time() < npt.MARKET_CLOSE]
    if not day_bars:
        return None

    closed_day_bars, _, settle_info = nsf.filter_closed_bars(day_bars, now_dt=st["now"], interval_sec=300)
    use_bars = closed_day_bars if closed_day_bars else day_bars

    or_end_dt = datetime.datetime.combine(session_date, datetime.time(9, 30), tzinfo=npt.IST)
    or_bars = [b for b in use_bars if b["dt"] < or_end_dt]
    if not or_bars:
        return None

    or_high = round(max(b["h"] for b in or_bars), 2)
    or_low = round(min(b["l"] for b in or_bars), 2)
    or_mid = round((or_high + or_low) / 2.0, 2)
    after_or = [b for b in use_bars if b["dt"] >= or_end_dt]
    trig = next((b for b in after_or if b["c"] > or_high), None)

    last_px = float(chart["price"] or use_bars[-1]["c"])
    price_source = "Yahoo Live"
    price_detail = "Yahoo 5m ORB"
    feed = get_angel_feed()
    if feed.is_connected():
        aq = feed.get_equity_ltp(sym)
        if aq and aq.get("ltp") and aq["ltp"] > 0:
            last_px = float(aq["ltp"])
            price_source = "ANGEL_LIVE"
            price_detail = f"Angel SmartAPI ({aq.get('tradingsymbol')})"

    vol_info = nsf.evaluate_equity_volume(trig, or_bars, min_volume_x=nsf.DEFAULT_MIN_VOLUME_X)
    has_daily = any(t in ("breakout_20d", "bull_flag", "reclaim_ma20", "oversold_bounce") for t in daily_tags)

    if trig:
        status = "TRIGGERED" if vol_info["vol_confirmed"] else "WEAK_VOL"
        entry_ref = float(trig["c"])
        setups = ["orb"] + [t for t in daily_tags if t != "orb"]
    elif has_daily:
        status = "SETUP"
        entry_ref = last_px
        setups = list(daily_tags)
    else:
        status = "WAITING"
        entry_ref = max(last_px, or_high + npt.nse_tick(or_high))
        setups = ["orb_watch"]

    stop_bundle = nsf.compute_stop_alternatives(
        entry_ref,
        or_high,
        or_low,
        bars=use_bars,
        tick=npt.nse_tick(entry_ref),
        side="LONG",
        min_risk_pct=nsf.MIN_RISK_PCT,
    )
    stop_alts = stop_bundle["stop_alternatives"]
    stop_mode = "or_mid" if entry_ref > or_mid else "atr14"
    chosen_stop = stop_alts[stop_mode]
    if chosen_stop >= entry_ref:
        return None

    try:
        sized = npt.size_trade(entry_ref, chosen_stop, None, cfg)
    except npt.PaperTraderError:
        return None

    chg_sl = npt.calculate_round_trip_charges(sized["entry"], sized["stop"], sized["qty"], cfg)["total"]
    chg_tgt = npt.calculate_round_trip_charges(sized["entry"], sized["target"], sized["qty"], cfg)["total"]
    exp_max_loss = round((sized["entry"] - sized["stop"]) * sized["qty"] + chg_sl, 2)
    exp_profit = round((sized["target"] - sized["entry"]) * sized["qty"] - chg_tgt, 2)
    rr = round((sized["target"] - sized["entry"]) / sized["risk_per_share"], 2)

    setup_badges_txt = ", ".join(s.upper().replace("_", " ") for s in setups[:3])
    if trig:
        trig_note = (
            f"ORB at {(trig['dt'] + datetime.timedelta(minutes=5)).strftime('%H:%M IST')} @ ₹{trig['c']:,.2f} "
            f"({vol_info['vol_label']})"
        )
    elif has_daily:
        trig_note = f"Daily setup [{setup_badges_txt}] @ ₹{last_px:,.2f}"
    else:
        trig_note = f"Last ₹{last_px:,.2f}; awaiting closed 5m > OR High ₹{or_high:,.2f}"

    eq_tick = npt.nse_tick(sized["entry"])
    eq_atr = stop_bundle.get("atr14")
    eq_raw_band = (0.20 * float(eq_atr)) if eq_atr else (sized["entry"] * 0.002)
    eq_band = max(eq_tick * 2.0, min(max(eq_tick * 4.0, sized["entry"] * 0.005), eq_raw_band))
    eq_range_low = max(eq_tick, npt.round_to_tick(sized["entry"] - eq_band, "down"))
    eq_range_high = npt.round_to_tick(sized["entry"] + eq_band, "up")

    return {
        "id": f"eq-{sym}",
        "mode": "equity",
        "status": status,
        "title": f"BUY {sym}",
        "symbol": sym,
        "strike": None,
        "option_type": None,
        "expiry": None,
        "spot_price": round(last_px, 2),
        "spot_trigger": or_high,
        "spot_sl": chosen_stop,
        "spot_atr14": stop_bundle.get("atr14"),
        "entry_price": sized["entry"],
        "entry_range_low": eq_range_low,
        "entry_range_high": eq_range_high,
        "stop_loss": sized["stop"],
        "target_price": sized["target"],
        "stop_mode": stop_mode,
        "stop_alternatives": stop_alts,
        "spread_guard_ok": True,
        "settle_ok": bool(settle_info.get("settle_ok", True)),
        "vol_confirmed": bool(vol_info.get("vol_confirmed", False)) if trig else bool(has_daily),
        "vol_flag": vol_info.get("vol_flag", "WAIT") if trig else ("SETUP_OK" if has_daily else "WAIT"),
        "vol_ratio": vol_info.get("vol_ratio"),
        "vol_label": vol_info.get("vol_label") if trig else (setup_badges_txt if has_daily else "Awaiting ORB"),
        "setups": setups,
        "rupee_volume": round(rupee_vol, 0),
        "lots": sized["qty"],
        "lot_size": 1,
        "qty": sized["qty"],
        "capital_required": sized["trade_value"],
        "est_charges": sized["est_total_charges"],
        "expected_max_loss_net": exp_max_loss,
        "expected_profit_net": exp_profit,
        "rr_ratio": rr,
        "source": price_source,
        "source_detail": f"{price_detail} · {setup_badges_txt}",
        "is_estimated": False,
        "rationale": f"{trig_note} | OR ₹{or_low:,.2f}–₹{or_high:,.2f} | ATR14 ₹{stop_bundle.get('atr14') or 0:.2f}",
        "_ctx": {
            "bars_5m": bars,
            "session_date": session_date.isoformat(),
            "eq_vwap": nno.compute_vwap(use_bars),
            "vol_ratio": vol_info.get("vol_ratio"),
        },
    }


def _build_equity_ideas(cfg: Dict[str, Any]) -> Dict[str, Any]:
    st = npt.market_status(cfg)
    universe_syms, wl_hits = _equity_candidate_symbols(limit=120)

    # Stage 1: Fast batched Yahoo spark scan across liquid NSE universe (min ₹20, min 500k vol)
    spark_data: Dict[str, Dict[str, Any]] = {}
    batches = [universe_syms[i : i + 20] for i in range(0, len(universe_syms), 20)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_fetch_spark_daily_batch, b) for b in batches]
        for fut in as_completed(futs):
            try:
                spark_data.update(fut.result())
            except Exception:
                pass

    scored_stage1: List[Tuple[int, int, float, str, List[str]]] = []
    for sym in universe_syms:
        row = spark_data.get(sym)
        if not row:
            continue
        px = row["price"]
        vol = row["volume"]
        if px < 20.0 or vol < 500000:
            continue
        tags, _ = nsf.find_daily_setups(row["closes"])
        # Keep liquid watchlist hits, multi-pattern matches, or top rupee-volume leaders
        rupee_vol = px * vol
        is_wl = 1 if sym in wl_hits else 0
        scored_stage1.append((len(tags), is_wl, rupee_vol, sym, tags))

    if scored_stage1:
        scored_stage1.sort(key=lambda x: (-(1 if x[0] > 0 else 0), -x[1], -x[0], -x[2]))
        top_stage2 = [(item[3], item[4], item[2]) for item in scored_stage1[:12]]
    else:
        top_stage2 = [(s, [], 0.0) for s in EQUITY_FALLBACK_SYMBOLS[:8]]

    # Stage 2: Concurrent 5m ORB + SETTLE + Volume Confirmation + ATR stops on top 12
    raw_ideas: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(_evaluate_single_equity_idea, sym, tags, rvol, cfg, st) for sym, tags, rvol in top_stage2]
        for fut in as_completed(futs):
            try:
                idea = fut.result()
                if idea:
                    raw_ideas.append(idea)
            except Exception:
                pass

    status_rank = {"TRIGGERED": 0, "SETUP": 1, "WEAK_VOL": 2, "WAITING": 3}
    raw_ideas.sort(
        key=lambda x: (
            status_rank.get(x["status"], 4),
            -len(x.get("setups") or []),
            -(x.get("rupee_volume") or 0.0),
            -x["expected_profit_net"],
        )
    )
    ideas = raw_ideas[:8]

    feed = get_angel_feed()
    fut_data = feed.get_nifty_futures_intraday() if feed.is_connected() else {"available": False}
    mkt_snap = feed.get_confluence_market_snapshot() if feed.is_connected() else {"available": False, "quotes": {}}

    # Stage 3: Attach 60-Day Time Machine odds & Confluence Guardrail scores
    if ideas:
        with ThreadPoolExecutor(max_workers=4) as pool:
            tm_futs = {
                pool.submit(
                    ntm.evaluate_trade_odds,
                    idea["symbol"],
                    idea["entry_price"],
                    idea["stop_loss"],
                    idea["target_price"],
                    "buy",
                    idea.get("stop_mode", "or_mid"),
                    ntm.DEFAULT_UI_REPLAYS,
                    f"{idea['symbol']} 60d",
                ): idea
                for idea in ideas
            }
            for fut, idea in tm_futs.items():
                try:
                    idea["time_machine"] = fut.result()
                except Exception:
                    idea["time_machine"] = {"available": False, "verdict": "NEUTRAL", "verdict_label": "UNAVAILABLE"}

        for idea in ideas:
            ctx = idea.pop("_ctx", {}) or {}
            idea["confluence"] = nc.evaluate_confluence(
                symbol=idea["symbol"],
                direction="BULLISH",
                spot_price=idea["entry_price"],
                spot_stop=idea["stop_loss"],
                bars_5m=ctx.get("bars_5m") or [],
                session_date=ctx.get("session_date"),
                orb_status=idea["status"],
                settle_ok=bool(idea.get("settle_ok", True)),
                vol_confirmed=bool(idea.get("vol_confirmed", False)),
                time_machine=idea.get("time_machine"),
                futures_data=fut_data,
                market_snapshot=mkt_snap,
                equity_vwap=ctx.get("eq_vwap"),
                equity_vol_ratio=ctx.get("vol_ratio"),
                now_dt=st["now"],
            )
        ideas.sort(
            key=lambda x: (
                status_rank.get(x["status"], 4),
                -(x.get("confluence") or {}).get("score", 0),
                -(x.get("rupee_volume") or 0.0),
            )
        )

    trig_cnt = sum(1 for i in ideas if i["status"] == "TRIGGERED")
    setup_cnt = sum(1 for i in ideas if i["status"] == "SETUP")
    weak_cnt = sum(1 for i in ideas if i["status"] == "WEAK_VOL")
    return {
        "mode": "equity",
        "generated_at": st["now"].strftime("%Y-%m-%d %H:%M:%S IST"),
        "insight": {
            "headline": (
                f"Scanned {len(spark_data) or len(top_stage2)} liquid NSE stocks (₹20+, 500k+ vol): "
                f"{trig_cnt} confirmed ORB, {setup_cnt} daily setups, {weak_cnt} weak-vol triggers."
            ),
            "top_pick": ideas[0]["title"] if ideas else "No qualified equity setup",
        },
        "ideas": ideas,
    }


def _evaluate_all_exits(cfg: Dict[str, Any], st: Dict[str, Any], spot_hint: Optional[float] = None, symbol_quote_hint: Optional[Tuple[str, float]] = None) -> List[Dict[str, Any]]:
    """Run SL / Target / flat_by exit checks across open option & equity trades."""
    closed_trades: List[Dict[str, Any]] = []
    if st["phase"] in ("PRE_OPEN", "WEEKEND", "HOLIDAY"):
        return closed_trades

    opt_conn = nno.get_db()
    try:
        opt_rows = opt_conn.execute("SELECT * FROM option_trades WHERE status = 'OPEN' ORDER BY id").fetchall()
        if opt_rows:
            spot = spot_hint
            if spot is None:
                spot = _fetch_fast_tick_quote("^NSEI", "5m")["price"]
            for r in opt_rows:
                q = _resolve_option_quote(spot, int(r["strike"]), r["option_type"], expiry_override=r["expiry"], iv_hint=r["iv_est"])
                cur_px = q["ltp"]
                reason = None
                if cur_px <= float(r["stop_price"]):
                    reason = "STOP"
                elif cur_px >= float(r["target_price"]):
                    reason = "TARGET"
                elif st["past_flat_by"] and (st["open"] or st["phase"] == "AFTER_CLOSE"):
                    reason = "SQUARE_OFF"
                if reason:
                    res = nno.close_option_trade_row(opt_conn, r, cur_px, reason, now_dt=st["now"])
                    nno.log_event(f"EXIT #{res['id']} [{reason}] @ ₹{res['exit_price']:.2f} ({q['source']}) | Net ₹{res['net_pnl']:+,.2f}")
                    closed_trades.append({"mode": "options", **res})
    finally:
        opt_conn.close()

    eq_conn = npt.get_db()
    try:
        eq_rows = eq_conn.execute("SELECT * FROM trades WHERE status = 'OPEN' ORDER BY id").fetchall()
        for r in eq_rows:
            sym = str(r["symbol"]).upper()
            if symbol_quote_hint and symbol_quote_hint[0] == sym:
                live_px = symbol_quote_hint[1]
            else:
                try:
                    live_px = _fetch_fast_tick_quote(sym, "5m")["price"]
                except Exception:
                    continue
            reason = None
            if live_px <= float(r["stop_price"]):
                reason = "STOP"
            elif live_px >= float(r["target_price"]):
                reason = "TARGET"
            elif st["past_flat_by"] and (st["open"] or st["phase"] == "AFTER_CLOSE"):
                reason = "SQUARE_OFF"
            if reason:
                res = npt.close_trade_record(eq_conn, r, live_px, reason, cfg, now_dt=st["now"])
                npt.log_event(f"EXIT #{res['id']} {sym} [{reason}] @ ₹{res['exit_price']:.2f} | Net ₹{res['net_pnl']:+,.2f}")
                closed_trades.append({"mode": "equity", **res})
    finally:
        eq_conn.close()

    return closed_trades


def _build_pnl_payload(cfg: Dict[str, Any], st: Dict[str, Any], spot_hint: Optional[float] = None, symbol_quote_hint: Optional[Tuple[str, float]] = None) -> Dict[str, Any]:
    risk = _combined_risk_summary(cfg, st["today"])
    opt_conn = nno.get_db()
    eq_conn = npt.get_db()
    try:
        opt_rows = opt_conn.execute("SELECT * FROM option_trades ORDER BY id DESC").fetchall()
        eq_rows = eq_conn.execute("SELECT * FROM trades ORDER BY id DESC").fetchall()
    finally:
        opt_conn.close()
        eq_conn.close()

    open_trades: List[Dict[str, Any]] = []
    closed_trades: List[Dict[str, Any]] = []

    has_open_opt = any(r["status"] == "OPEN" for r in opt_rows)
    spot = spot_hint
    if has_open_opt and spot is None:
        try:
            spot = _fetch_fast_tick_quote("^NSEI", "5m")["price"]
        except Exception:
            spot = None

    for r in opt_rows:
        contract = f"NIFTY {r['expiry']} {r['strike']} {r['option_type']}"
        rd = dict(r)
        qty = int(rd["qty"])
        entry_p = float(rd["entry_price"])
        stop_p = float(rd["stop_price"])
        tgt_p = float(rd["target_price"])

        chg_tgt = nno.calculate_fno_round_trip_charges(entry_p, tgt_p, qty)["total"]
        chg_sl = nno.calculate_fno_round_trip_charges(entry_p, stop_p, qty)["total"]
        actual_exp_profit = round((tgt_p - entry_p) * qty - chg_tgt, 2)
        actual_exp_loss = round((entry_p - stop_p) * qty + chg_sl, 2)

        idea_mid = rd.get("idea_entry_mid")
        slip_per_u = rd.get("slippage_inr")
        if slip_per_u is None and idea_mid is not None:
            slip_per_u = round(entry_p - float(idea_mid), 2)
        slip_total = round(float(slip_per_u) * qty, 2) if slip_per_u is not None else None

        common_meta = {
            "symbol": "^NSEI",
            "contract": contract,
            "strike": rd["strike"],
            "option_type": rd["option_type"],
            "expiry": rd["expiry"],
            "lots": rd["lots"],
            "qty": qty,
            "entry_price": entry_p,
            "stop_loss": stop_p,
            "target_price": tgt_p,
            "capital_deployed": round(entry_p * qty, 2),
            "buy_charges": float(rd.get("buy_charges") or 0.0),
            "sell_charges": float(rd.get("sell_charges") or 0.0),
            "actual_expected_profit": actual_exp_profit,
            "actual_expected_loss": actual_exp_loss,
            "fill_source": rd.get("fill_source") or rd.get("premium_source"),
            "stop_mode": rd.get("stop_mode") or "or_mid",
            "spot_at_entry": rd.get("spot_at_entry"),
            "spot_trigger": rd.get("spot_trigger"),
            "spot_sl": rd.get("spot_sl"),
            "idea_entry_low": rd.get("idea_entry_low"),
            "idea_entry_high": rd.get("idea_entry_high"),
            "idea_entry_mid": idea_mid,
            "idea_stop_price": rd.get("idea_stop_price"),
            "idea_target_price": rd.get("idea_target_price"),
            "idea_qty": rd.get("idea_qty"),
            "idea_expected_profit": rd.get("idea_expected_profit"),
            "idea_expected_loss": rd.get("idea_expected_loss"),
            "idea_source": rd.get("idea_source"),
            "slippage_per_unit": slip_per_u,
            "slippage_total_inr": slip_total,
            "opened_at": rd["opened_at"],
            "notes": rd.get("notes"),
        }

        if r["status"] == "OPEN":
            live_px, src, src_detail, is_est = (None, "Unavailable", "", True)
            unrl_gross, unrl_net, chg_live = (0.0, 0.0, 0.0)
            if spot is not None:
                q = _resolve_option_quote(spot, int(r["strike"]), r["option_type"], expiry_override=r["expiry"], iv_hint=r["iv_est"])
                live_px = q["ltp"]
                src = q["source"]
                src_detail = q["source_detail"]
                is_est = q["is_estimated"]
                unrl_gross = round((live_px - entry_p) * qty, 2)
                chg_live = nno.calculate_fno_round_trip_charges(entry_p, live_px, qty)["total"]
                unrl_net = round(unrl_gross - chg_live, 2)
            open_trades.append({
                "id": r["id"], "mode": "options",
                **common_meta,
                "live_price": live_px, "price_source": src, "price_source_detail": src_detail, "is_estimated": is_est,
                "spot_live": spot,
                "unrealized_gross_pnl": unrl_gross, "unrealized_net_pnl": unrl_net,
                "live_est_charges": chg_live,
                "risk_inr": r["risk_inr"],
            })
        else:
            closed_trades.append({
                "id": r["id"], "mode": "options",
                **common_meta,
                "exit_price": r["exit_price"],
                "exit_reason": r["exit_reason"], "total_charges": r["total_charges"],
                "gross_pnl": r["gross_pnl"], "net_pnl": r["net_pnl"],
                "closed_at": r["closed_at"],
            })

    for r in eq_rows:
        sym = str(r["symbol"]).upper()
        rd = dict(r)
        qty = int(rd["qty"])
        entry_p = float(rd["entry_price"])
        stop_p = float(rd["stop_price"])
        tgt_p = float(rd["target_price"])

        chg_tgt = npt.calculate_round_trip_charges(entry_p, tgt_p, qty, cfg)["total"]
        chg_sl = npt.calculate_round_trip_charges(entry_p, stop_p, qty, cfg)["total"]
        actual_exp_profit = round((tgt_p - entry_p) * qty - chg_tgt, 2)
        actual_exp_loss = round((entry_p - stop_p) * qty + chg_sl, 2)

        idea_mid = rd.get("idea_entry_mid")
        slip_per_u = rd.get("slippage_inr")
        if slip_per_u is None and idea_mid is not None:
            slip_per_u = round(entry_p - float(idea_mid), 2)
        slip_total = round(float(slip_per_u) * qty, 2) if slip_per_u is not None else None

        eq_meta = {
            "symbol": sym,
            "contract": sym,
            "strike": None,
            "option_type": None,
            "expiry": None,
            "lots": qty,
            "qty": qty,
            "entry_price": entry_p,
            "stop_loss": stop_p,
            "target_price": tgt_p,
            "capital_deployed": round(entry_p * qty, 2),
            "buy_charges": float(rd.get("buy_charges") or 0.0),
            "sell_charges": float(rd.get("sell_charges") or 0.0),
            "actual_expected_profit": actual_exp_profit,
            "actual_expected_loss": actual_exp_loss,
            "fill_source": rd.get("fill_source") or "Live Fill",
            "stop_mode": rd.get("stop_mode") or "or_mid",
            "spot_at_entry": entry_p,
            "spot_trigger": rd.get("idea_target_price"),
            "spot_sl": stop_p,
            "idea_entry_low": rd.get("idea_entry_low"),
            "idea_entry_high": rd.get("idea_entry_high"),
            "idea_entry_mid": idea_mid,
            "idea_stop_price": rd.get("idea_stop_price"),
            "idea_target_price": rd.get("idea_target_price"),
            "idea_qty": rd.get("idea_qty"),
            "idea_expected_profit": rd.get("idea_expected_profit"),
            "idea_expected_loss": rd.get("idea_expected_loss"),
            "idea_source": rd.get("idea_source"),
            "slippage_per_unit": slip_per_u,
            "slippage_total_inr": slip_total,
            "opened_at": rd["opened_at"],
            "notes": rd.get("notes"),
        }

        if r["status"] == "OPEN":
            live_px, src, src_detail, is_est = (None, "Unavailable", "", False)
            unrl_gross, unrl_net, chg_live = (0.0, 0.0, 0.0)
            try:
                if symbol_quote_hint and symbol_quote_hint[0] == sym:
                    live_px = symbol_quote_hint[1]
                    src = "ANGEL_LIVE" if get_angel_feed().is_connected() else "Yahoo Live"
                    src_detail = "Angel SmartAPI" if src == "ANGEL_LIVE" else "Yahoo chart quote"
                else:
                    q_eq = _fetch_fast_tick_quote(sym, "5m")
                    live_px = q_eq["price"]
                    src = q_eq.get("price_source") or "Yahoo Live"
                    src_detail = "Angel SmartAPI" if src == "ANGEL_LIVE" else "Yahoo chart quote"
                if live_px is not None:
                    unrl_gross = round((live_px - entry_p) * qty, 2)
                    chg_live = npt.calculate_round_trip_charges(entry_p, live_px, qty, cfg)["total"]
                    unrl_net = round(unrl_gross - chg_live, 2)
            except Exception:
                pass
            open_trades.append({
                "id": r["id"], "mode": "equity",
                **eq_meta,
                "live_price": live_px, "price_source": src, "price_source_detail": src_detail, "is_estimated": is_est,
                "spot_live": live_px,
                "unrealized_gross_pnl": unrl_gross, "unrealized_net_pnl": unrl_net,
                "live_est_charges": chg_live,
                "risk_inr": r["risk_inr"],
            })
        else:
            closed_trades.append({
                "id": r["id"], "mode": "equity",
                **eq_meta,
                "exit_price": r["exit_price"],
                "exit_reason": r["exit_reason"], "total_charges": r["total_charges"],
                "gross_pnl": r["gross_pnl"], "net_pnl": r["net_pnl"],
                "closed_at": r["closed_at"],
            })

    real_gross = round(sum(float(t["gross_pnl"] or 0.0) for t in closed_trades), 2)
    total_chg = round(sum(float(t["total_charges"] or 0.0) for t in closed_trades), 2)
    real_net = round(sum(float(t["net_pnl"] or 0.0) for t in closed_trades), 2)
    unrl_net_sum = round(sum(float(t["unrealized_net_pnl"] or 0.0) for t in open_trades), 2)
    wins = sum(1 for t in closed_trades if float(t["net_pnl"] or 0.0) > 0)
    win_rate = round(100.0 * wins / len(closed_trades), 1) if closed_trades else 0.0

    return {
        "open_trades": open_trades,
        "closed_trades": closed_trades,
        "summary": {
            "realized_gross_pnl": real_gross,
            "total_charges": total_chg,
            "realized_net_pnl": real_net,
            "unrealized_net_pnl": unrl_net_sum,
            "win_rate": win_rate,
            "open_count": len(open_trades),
            "closed_count": len(closed_trades),
            "daily_risk_used": risk["committed_risk"],
            "max_daily_loss_inr": risk["max_daily_loss_inr"],
            "remaining_daily_risk": risk["remaining_risk"],
            "available_capital": risk["available_capital"],
        },
        "logs": _read_recent_logs(60),
    }


# ---------------------------------------------------------------------------
# FastAPI Routes
# ---------------------------------------------------------------------------

@app.get("/api/status")
def api_status():
    try:
        cfg = nno.load_config()
        st = nno.market_status(cfg)
        risk = _combined_risk_summary(cfg, st["today"])
        angel_st = get_angel_feed().status()
        return {
            "data_source": angel_st["data_source"],
            "connected": angel_st["connected"],
            "last_tick_ist": angel_st["last_tick_ist"],
            "angel_feed": angel_st,
            "market": {
                "open": st["open"],
                "phase": st["phase"],
                "reason": st["reason"],
                "now_ist": st["now"].strftime("%Y-%m-%d %H:%M:%S IST"),
                "today": st["today"],
                "can_enter": st["can_enter"],
                "past_cutoff": st["past_cutoff"],
                "past_flat_by": st["past_flat_by"],
            },
            "config": {
                "capital_inr": risk["capital_inr"],
                "max_loss_per_trade_inr": risk["max_loss_per_trade_inr"],
                "max_daily_loss_inr": risk["max_daily_loss_inr"],
                "max_position_pct": float(cfg.get("max_position_pct", 100.0)),
                "no_entries_after": st["no_entries_after"],
                "flat_by": st["flat_by"],
                "nifty_lot_size": int(cfg.get("nifty_lot_size") or nno.DEFAULT_LOT_SIZE),
            },
            "risk": risk,
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/live-tick")
def api_live_tick(
    symbol: str = Query("^NSEI"),
    interval: str = Query("5m"),
    auto_exit: int = Query(1),
):
    """Fast 2s tick endpoint: live price, latest candle, MTM P&L, and instant SL/Target/flat_by exits."""
    try:
        cfg = nno.load_config()
        st = nno.market_status(cfg)
        tick = _fetch_fast_tick_quote(symbol, interval=interval)
        sym = tick["symbol"]
        px = tick["price"]

        spot_hint = px if sym == "^NSEI" else None
        sym_hint = (sym, px)
        newly_closed = _evaluate_all_exits(cfg, st, spot_hint=spot_hint, symbol_quote_hint=sym_hint) if auto_exit else []

        pnl = _build_pnl_payload(cfg, st, spot_hint=spot_hint, symbol_quote_hint=sym_hint)
        risk = _combined_risk_summary(cfg, st["today"])
        active_trades = _active_trades_for_chart(sym, px, cfg)
        angel_st = get_angel_feed().status()

        return {
            "symbol": sym,
            "interval": interval,
            "price": px,
            "price_source": tick.get("price_source") or "FALLBACK_YAHOO",
            "data_source": angel_st["data_source"],
            "connected": angel_st["connected"],
            "last_tick_ist": angel_st["last_tick_ist"] or tick.get("tick_updated_ist"),
            "tick_age_sec": tick.get("tick_age_sec") if tick.get("tick_age_sec") is not None else angel_st.get("tick_age_sec"),
            "angel_feed": angel_st,
            "prev_close": tick["prev_close"],
            "latest_candle": tick["latest_candle"],
            "updated_at_ist": st["now"].strftime("%H:%M:%S IST"),
            "updated_epoch_ms": int(time.time() * 1000),
            "market": {
                "open": st["open"],
                "phase": st["phase"],
                "reason": st["reason"],
                "now_ist": st["now"].strftime("%Y-%m-%d %H:%M:%S IST"),
                "today": st["today"],
                "can_enter": st["can_enter"],
                "past_cutoff": st["past_cutoff"],
                "past_flat_by": st["past_flat_by"],
            },
            "risk": risk,
            "active_trades": active_trades,
            "pnl": pnl,
            "newly_closed": newly_closed,
        }
    except (nno.OptionsError, npt.PaperTraderError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/option-ltp")
def api_get_option_ltp():
    conn = nno.get_db()
    try:
        _ensure_ltp_table(conn)
        rows = conn.execute("SELECT * FROM option_ltp_feeds ORDER BY updated_at DESC").fetchall()
        return {"feeds": [dict(r) for r in rows]}
    finally:
        conn.close()


@app.post("/api/option-ltp")
def api_set_option_ltp(req: OptionLtpRequest):
    if req.ltp <= 0:
        raise HTTPException(status_code=400, detail="ltp must be greater than 0.")
    ltp_r = nno.round_option_tick(float(req.ltp), "nearest")
    now_str = nno.now_ist().strftime("%Y-%m-%d %H:%M:%S IST")

    strike = req.strike
    opt_type = req.option_type
    expiry = req.expiry

    if req.trade_id is not None and (not strike or not opt_type):
        conn = nno.get_db()
        try:
            row = conn.execute("SELECT * FROM option_trades WHERE id = ?", (req.trade_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail=f"Option trade #{req.trade_id} not found.")
            strike = int(row["strike"])
            opt_type = row["option_type"]
            expiry = row["expiry"]
        finally:
            conn.close()

    if not strike or not opt_type:
        raise HTTPException(status_code=400, detail="Provide strike + option_type (CE/PE) or trade_id.")
    opt_type = opt_type.upper()
    if opt_type not in ("CE", "PE"):
        raise HTTPException(status_code=400, detail="option_type must be CE or PE.")
    expiry = expiry or nno.next_nifty_expiry().strftime("%d-%b-%Y")

    spot_ref = None
    try:
        spot_ref = _fetch_fast_tick_quote("^NSEI", "5m")["price"]
    except Exception:
        pass

    key = _contract_key(expiry, strike, opt_type)
    src = (req.source or "MANUAL_LTP").strip() or "MANUAL_LTP"
    conn = nno.get_db()
    try:
        _ensure_ltp_table(conn)
        conn.execute(
            """
            INSERT INTO option_ltp_feeds (contract_key, expiry, strike, option_type, ltp, spot_ref, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(contract_key) DO UPDATE SET
                ltp = excluded.ltp,
                spot_ref = excluded.spot_ref,
                source = excluded.source,
                updated_at = excluded.updated_at
            """,
            (key, expiry, int(strike), opt_type, ltp_r, spot_ref, src, now_str),
        )
        conn.commit()
    finally:
        conn.close()

    _IDEAS_CACHE.clear()
    nno.log_event(f"SYNCED OPTION LTP: NIFTY {expiry} {strike} {opt_type} = ₹{ltp_r:.2f} ({src})")
    return {
        "contract_key": key,
        "expiry": expiry,
        "strike": int(strike),
        "option_type": opt_type,
        "ltp": ltp_r,
        "spot_ref": spot_ref,
        "source": src,
        "updated_at": now_str,
    }


@app.delete("/api/option-ltp")
def api_clear_option_ltp(
    strike: Optional[int] = Query(None),
    option_type: Optional[str] = Query(None),
    expiry: Optional[str] = Query(None),
):
    conn = nno.get_db()
    try:
        _ensure_ltp_table(conn)
        if strike and option_type:
            exp = expiry or nno.next_nifty_expiry().strftime("%d-%b-%Y")
            conn.execute("DELETE FROM option_ltp_feeds WHERE contract_key = ?", (_contract_key(exp, strike, option_type),))
        else:
            conn.execute("DELETE FROM option_ltp_feeds")
        conn.commit()
    finally:
        conn.close()
    _IDEAS_CACHE.clear()
    return {"cleared": True}


@app.post("/api/ltp/sync")
def api_ltp_sync(req: OptionLtpRequest):
    return api_set_option_ltp(req)


@app.get("/api/live-quote")
def api_live_quote(
    mode: str = Query("options"),
    symbol: str = Query("^NSEI"),
    strike: Optional[int] = Query(None),
    option_type: Optional[str] = Query(None),
    expiry: Optional[str] = Query(None),
    fresh: int = Query(1),
):
    """Fresh millisecond quote endpoint for the live Order Ticket preview."""
    try:
        m = mode.lower().strip()
        is_fresh = bool(fresh)
        if m == "options":
            if not strike or not option_type:
                raise HTTPException(status_code=400, detail="Options quote requires strike and option_type")
            spot_q = _fetch_fast_tick_quote("^NSEI", "5m", force_fresh=is_fresh)
            quote = _resolve_option_quote(spot_q["price"], strike, option_type, expiry_override=expiry, force_fresh=is_fresh)
            return {
                "mode": "options",
                "price": quote["ltp"],
                "source": quote["source"],
                "source_detail": quote["source_detail"],
                "is_estimated": quote["is_estimated"],
                "spot_price": spot_q["price"],
                "delta": quote["delta"],
                "updated_at_ist": nno.now_ist().strftime("%H:%M:%S IST"),
                "updated_epoch_ms": int(time.time() * 1000),
            }
        sym = npt.normalize_symbol(symbol)
        tick = _fetch_fast_tick_quote(sym, "5m", force_fresh=is_fresh)
        return {
            "mode": "equity",
            "symbol": sym,
            "price": tick["price"],
            "source": tick.get("price_source") or "Yahoo Live",
            "source_detail": tick.get("tick_updated_ist") or "Live feed",
            "is_estimated": False,
            "updated_at_ist": nno.now_ist().strftime("%H:%M:%S IST"),
            "updated_epoch_ms": int(time.time() * 1000),
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/chart")
def api_chart(
    symbol: str = Query("^NSEI"),
    interval: str = Query("5m"),
    range: str = Query("1d"),
):
    try:
        cfg = nno.load_config()
        chart = _fetch_chart_series(symbol, interval=interval, rng=range)
        chart["active_trades"] = _active_trades_for_chart(symbol, chart["price"], cfg)
        chart["updated_at_ist"] = nno.now_ist().strftime("%H:%M:%S IST")
        chart["updated_epoch_ms"] = int(time.time() * 1000)
        return chart
    except (nno.OptionsError, npt.PaperTraderError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/ideas")
def api_ideas(
    mode: str = Query("options"),
    strike_mode: str = Query("atm"),
    refresh: int = Query(0),
):
    m = mode.lower()
    if m not in ("options", "equity"):
        raise HTTPException(status_code=400, detail="mode must be 'options' or 'equity'")
    sm = strike_mode.lower() if strike_mode.lower() in ("atm", "itm1") else "atm"
    cache_key = f"{m}:{sm}"

    now_ts = time.time()
    if not refresh and cache_key in _IDEAS_CACHE:
        ts, cached = _IDEAS_CACHE[cache_key]
        if now_ts - ts < _CACHE_TTL_SEC:
            return cached

    try:
        cfg = nno.load_config()
        if refresh and m == "options":
            _fetch_nse_chain_cached(force=True)
        payload = _build_options_ideas(cfg, strike_mode=sm) if m == "options" else _build_equity_ideas(cfg)
        try:
            import idea_tracker
            idea_tracker.record_payload(payload, cfg)
        except Exception as _e:
            nno.log_event(f"WARN idea_tracker hook failed: {_e}")
        _IDEAS_CACHE[cache_key] = (now_ts, payload)
        return payload
    except (nno.OptionsError, npt.PaperTraderError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/trade/execute")
def api_trade_execute(req: ExecuteTradeRequest):
    cfg = nno.load_config()
    st = nno.market_status(cfg)
    mode = req.mode.lower().strip()
    if mode not in ("options", "equity"):
        raise HTTPException(status_code=400, detail="mode must be 'options' or 'equity'")

    if not req.force:
        if not st["open"]:
            raise HTTPException(status_code=400, detail=f"Cannot open trade: {st['reason']} (enable Simulate After-Hours if testing closed market).")
        if st["past_cutoff"]:
            raise HTTPException(status_code=400, detail=f"Cannot enter after cutoff {st['no_entries_after']} IST.")

    if req.lots_or_qty <= 0:
        raise HTTPException(status_code=400, detail="lots_or_qty must be positive.")

    risk_summary = _combined_risk_summary(cfg, st["today"])
    if risk_summary["breached"]:
        raise HTTPException(
            status_code=400,
            detail=f"Daily loss limit breached: realized loss ₹{risk_summary['realized_loss']:,.2f} >= ₹{risk_summary['max_daily_loss_inr']:,.2f}.",
        )

    if mode == "options":
        if not req.strike or not req.option_type:
            raise HTTPException(status_code=400, detail="Options trade requires strike and option_type (CE or PE).")
        opt_type = req.option_type.upper()
        if opt_type not in ("CE", "PE"):
            raise HTTPException(status_code=400, detail="option_type must be CE or PE.")

        is_market = req.order_type.upper() == "MARKET" or not req.entry_price
        lot_size = int(req.lot_size or cfg.get("nifty_lot_size") or nno.DEFAULT_LOT_SIZE)
        nsei = nno.fetch_nsei_data(rng="5d", interval="5m")
        spot = nsei["spot"]
        feed = get_angel_feed()
        if feed.is_connected():
            aq = feed.get_spot_ltp("^NSEI", max_age_sec=0.0 if is_market else 3.0)
            if aq and aq.get("ltp") and aq["ltp"] > 0:
                spot = round(float(aq["ltp"]), 2)
        orb = nno.analyze_nifty_orb(nsei, st)
        quote = _resolve_option_quote(spot, req.strike, opt_type, expiry_override=req.expiry, force_fresh=is_market)

        raw_entry = float(quote["ltp"]) if is_market else float(req.entry_price)
        fill_src = quote["source"] if is_market else f"LIMIT ({quote['source']})"

        # Determine SL & Target at actual fill price
        eff_sl: Optional[float] = float(req.stop_loss)
        if raw_entry <= eff_sl + nno.OPTION_TICK:
            # Market price shifted below reference SL: preserve proportional risk pct from idea snapshot
            ref_e = float(req.idea_entry_mid or req.entry_price or raw_entry)
            ref_s = float(req.idea_stop_price or req.stop_loss)
            risk_frac = max(0.15, min(0.35, ((ref_e - ref_s) / ref_e) if ref_e > ref_s > 0 else 0.22))
            eff_sl = nno.round_option_tick(max(nno.OPTION_TICK, raw_entry * (1.0 - risk_frac)), "down")

        eff_tgt: Optional[float] = None
        if not req.recalc_target and req.target_price and float(req.target_price) > raw_entry + nno.OPTION_TICK:
            eff_tgt = float(req.target_price)

        eff_cfg = dict(cfg)
        eff_cfg["capital_inr"] = min(float(cfg.get("capital_inr", 200000.0)), risk_summary["available_capital"])
        use_custom_lots = None if req.auto_size else req.lots_or_qty

        try:
            sized = nno.size_option_trade(
                raw_entry, quote["delta"], None, eff_cfg,
                lot_size=lot_size, custom_sl=eff_sl,
                custom_target=eff_tgt, custom_lots=use_custom_lots,
            )
        except nno.OptionsError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        if risk_summary["committed_risk"] + sized["expected_max_loss_net"] > risk_summary["max_daily_loss_inr"]:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Daily loss guard blocked: committed risk ₹{risk_summary['committed_risk']:,.2f} + "
                    f"new risk ₹{sized['expected_max_loss_net']:,.2f} > limit ₹{risk_summary['max_daily_loss_inr']:,.2f}."
                ),
            )
        if sized["capital_required"] > risk_summary["available_capital"]:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Capital guard blocked: required ₹{sized['capital_required']:,.2f} > "
                    f"available capital ₹{risk_summary['available_capital']:,.2f}."
                ),
            )

        opened_at = st["now"].strftime("%Y-%m-%d %H:%M:%S IST")
        expiry = req.expiry or quote["expiry"]
        idea_mid = req.idea_entry_mid if req.idea_entry_mid is not None else req.entry_price
        slippage_u = round(sized["entry"] - float(idea_mid), 2) if idea_mid else None

        conn = nno.get_db()
        try:
            cur = conn.execute(
                """
                INSERT INTO option_trades (
                    expiry, strike, option_type, lots, lot_size, qty,
                    entry_price, stop_price, target_price,
                    spot_at_entry, spot_trigger, spot_sl, delta_est, iv_est, premium_source,
                    status, buy_charges, total_charges, risk_inr, opened_at, trade_date, notes,
                    idea_entry_low, idea_entry_high, idea_entry_mid,
                    idea_stop_price, idea_target_price, idea_qty,
                    idea_expected_profit, idea_expected_loss, idea_source,
                    stop_mode, fill_source, slippage_inr
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    expiry, int(req.strike), opt_type, sized["lots"], sized["lot_size"], sized["qty"],
                    sized["entry"], sized["stop"], sized["target"],
                    spot, orb.get("trigger_level") or spot, orb.get("or_mid"),
                    quote["delta"], quote["iv"], f"UI {req.order_type.upper()} ({quote['source']})",
                    sized["buy_charges"], sized["buy_charges"], sized["expected_max_loss_net"],
                    opened_at, st["today"], req.notes or "",
                    req.idea_entry_low, req.idea_entry_high, idea_mid,
                    req.idea_stop_price, req.idea_target_price, req.idea_qty,
                    req.idea_expected_profit, req.idea_expected_loss, req.idea_source or quote["source"],
                    req.stop_mode or "or_mid", fill_src, slippage_u,
                ),
            )
            conn.commit()
            tid = cur.lastrowid
            try:
                _save_entry_snapshot(conn, "option_trades", tid, req.idea_snapshot, req.override_ack)
            except Exception as _e:
                nno.log_event(f"WARN entry snapshot save failed (#{tid}): {_e}")
        finally:
            conn.close()

        msg = (
            f"PAPER OPTION BUY #{tid}: NIFTY {expiry} {req.strike} {opt_type} "
            f"{sized['lots']}L ({sized['qty']}Q) @ ₹{sized['entry']:.2f} ({fill_src}) | "
            f"SL ₹{sized['stop']:.2f} | TGT ₹{sized['target']:.2f}"
        )
        nno.log_event(msg)
        nno.send_telegram(cfg, msg)
        return {
            "id": tid,
            "mode": "options",
            "contract": f"NIFTY {expiry} {req.strike} {opt_type}",
            "lots": sized["lots"],
            "lot_size": sized["lot_size"],
            "qty": sized["qty"],
            "entry_price": sized["entry"],
            "stop_loss": sized["stop"],
            "target_price": sized["target"],
            "price_source": fill_src,
            "is_estimated": quote["is_estimated"],
            "capital_required": sized["capital_required"],
            "est_charges": sized["est_charges_rt"],
            "expected_max_loss_net": sized["expected_max_loss_net"],
            "expected_profit_net": sized["expected_profit_net"],
            "idea_entry_mid": idea_mid,
            "slippage_per_unit": slippage_u,
            "opened_at": opened_at,
        }

    # Equity execution
    sym = npt.normalize_symbol(req.symbol)
    is_market = req.order_type.upper() == "MARKET" or not req.entry_price
    if is_market:
        tick = _fetch_fast_tick_quote(sym, "5m", force_fresh=True)
        raw_entry = float(tick["price"])
        fill_src = tick.get("price_source") or "Yahoo Live"
    else:
        raw_entry = float(req.entry_price)
        fill_src = "LIMIT"

    eq_tick = npt.nse_tick(raw_entry)
    eff_sl = float(req.stop_loss)
    if raw_entry <= eff_sl + eq_tick:
        ref_e = float(req.idea_entry_mid or req.entry_price or raw_entry)
        ref_s = float(req.idea_stop_price or req.stop_loss)
        risk_frac = max(0.002, min(0.03, ((ref_e - ref_s) / ref_e) if ref_e > ref_s > 0 else 0.008))
        eff_sl = npt.round_to_tick(max(eq_tick, raw_entry * (1.0 - risk_frac)), "down")

    eff_tgt: Optional[float] = None
    if not req.recalc_target and req.target_price and float(req.target_price) > raw_entry + eq_tick:
        eff_tgt = float(req.target_price)

    eff_cfg = dict(cfg)
    eff_cfg["capital_inr"] = min(float(cfg.get("capital_inr", 200000.0)), risk_summary["available_capital"])
    use_custom_qty = None if req.auto_size else req.lots_or_qty

    try:
        sized = npt.size_trade(raw_entry, eff_sl, eff_tgt, eff_cfg, custom_qty=use_custom_qty)
    except npt.PaperTraderError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if risk_summary["committed_risk"] + sized["risk_inr"] > risk_summary["max_daily_loss_inr"]:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Daily loss guard blocked: committed risk ₹{risk_summary['committed_risk']:,.2f} + "
                f"new risk ₹{sized['risk_inr']:,.2f} > limit ₹{risk_summary['max_daily_loss_inr']:,.2f}."
            ),
        )
    if sized["trade_value"] > risk_summary["available_capital"]:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Capital guard blocked: order ₹{sized['trade_value']:,.2f} > "
                f"available capital ₹{risk_summary['available_capital']:,.2f}."
            ),
        )

    opened_at = st["now"].strftime("%Y-%m-%d %H:%M:%S IST")
    idea_mid = req.idea_entry_mid if req.idea_entry_mid is not None else req.entry_price
    slippage_u = round(sized["entry"] - float(idea_mid), 2) if idea_mid else None
    chg_tgt = npt.calculate_round_trip_charges(sized["entry"], sized["target"], sized["qty"], cfg)["total"]
    exp_profit = round((sized["target"] - sized["entry"]) * sized["qty"] - chg_tgt, 2)

    conn = npt.get_db()
    try:
        cur = conn.execute(
            """
            INSERT INTO trades (
                symbol, side, qty, entry_price, stop_price, target_price,
                status, buy_charges, total_charges, risk_inr,
                opened_at, trade_date, notes,
                idea_entry_low, idea_entry_high, idea_entry_mid,
                idea_stop_price, idea_target_price, idea_qty,
                idea_expected_profit, idea_expected_loss, idea_source,
                stop_mode, fill_source, slippage_inr
            ) VALUES (?, 'BUY', ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sym, sized["qty"], sized["entry"], sized["stop"], sized["target"],
                sized["buy_charges"], sized["buy_charges"], sized["risk_inr"],
                opened_at, st["today"], req.notes or "",
                req.idea_entry_low, req.idea_entry_high, idea_mid,
                req.idea_stop_price, req.idea_target_price, req.idea_qty,
                req.idea_expected_profit, req.idea_expected_loss, req.idea_source or fill_src,
                req.stop_mode or "or_mid", fill_src, slippage_u,
            ),
        )
        conn.commit()
        tid = cur.lastrowid
        try:
            _save_entry_snapshot(conn, "trades", tid, req.idea_snapshot, req.override_ack)
        except Exception as _e:
            npt.log_event(f"WARN entry snapshot save failed (#{tid}): {_e}")
    finally:
        conn.close()

    msg = f"PAPER BUY #{tid}: {sized['qty']} {sym} @ ₹{sized['entry']:.2f} ({fill_src}) | SL ₹{sized['stop']:.2f} | TGT ₹{sized['target']:.2f}"
    npt.log_event(msg)
    npt.send_telegram(cfg, msg)
    return {
        "id": tid,
        "mode": "equity",
        "contract": sym,
        "qty": sized["qty"],
        "entry_price": sized["entry"],
        "stop_loss": sized["stop"],
        "target_price": sized["target"],
        "price_source": fill_src,
        "capital_required": sized["trade_value"],
        "est_charges": sized["est_total_charges"],
        "expected_max_loss_net": sized["risk_inr"],
        "expected_profit_net": exp_profit,
        "idea_entry_mid": idea_mid,
        "slippage_per_unit": slippage_u,
        "opened_at": opened_at,
    }


@app.post("/api/trade/close")
def api_trade_close(req: CloseTradeRequest):
    cfg = nno.load_config()
    mode = req.mode.lower().strip()
    if mode == "options":
        conn = nno.get_db()
        try:
            row = conn.execute("SELECT * FROM option_trades WHERE id = ?", (req.id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail=f"Option trade #{req.id} not found.")
            if row["status"] != "OPEN":
                raise HTTPException(status_code=400, detail=f"Option trade #{req.id} is already CLOSED.")
            exit_px = req.exit_price
            if exit_px is None:
                spot = _fetch_fast_tick_quote("^NSEI", "5m")["price"]
                q = _resolve_option_quote(spot, int(row["strike"]), row["option_type"], expiry_override=row["expiry"], iv_hint=row["iv_est"])
                exit_px = q["ltp"]
            res = nno.close_option_trade_row(conn, row, exit_px, req.reason)
        finally:
            conn.close()
        nno.log_event(f"CLOSED OPTION #{res['id']} [{res['reason']}] @ ₹{res['exit_price']:.2f} | Net ₹{res['net_pnl']:+,.2f}")
        return {"mode": "options", **res}

    if mode == "equity":
        conn = npt.get_db()
        try:
            row = conn.execute("SELECT * FROM trades WHERE id = ?", (req.id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail=f"Equity trade #{req.id} not found.")
            if row["status"] != "OPEN":
                raise HTTPException(status_code=400, detail=f"Equity trade #{req.id} is already CLOSED.")
            exit_px = req.exit_price
            if exit_px is None:
                exit_px = _fetch_fast_tick_quote(row["symbol"], "5m")["price"]
            res = npt.close_trade_record(conn, row, exit_px, req.reason, cfg)
        finally:
            conn.close()
        npt.log_event(f"CLOSED #{res['id']} {res['symbol']} [{res['reason']}] @ ₹{res['exit_price']:.2f} | Net ₹{res['net_pnl']:+,.2f}")
        return {"mode": "equity", **res}

    raise HTTPException(status_code=400, detail="mode must be 'options' or 'equity'")


@app.post("/api/monitor/check")
def api_monitor_check():
    cfg = nno.load_config()
    st = nno.market_status(cfg)
    closed_trades = _evaluate_all_exits(cfg, st)
    risk = _combined_risk_summary(cfg, st["today"])
    return {
        "checked_at": st["now"].strftime("%Y-%m-%d %H:%M:%S IST"),
        "market_phase": st["phase"],
        "closed_trades": closed_trades,
        "open_count": int(risk["options_open_count"] + risk["equity_open_count"]),
    }


@app.get("/api/pnl")
def api_pnl():
    cfg = nno.load_config()
    st = nno.market_status(cfg)
    return _build_pnl_payload(cfg, st)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8055)
