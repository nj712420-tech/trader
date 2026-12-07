#!/home/dtp202505-u03/nse_trading/.ui_venv/bin/python3
"""
Angel One SmartAPI Live Market Data Adapter
===========================================
Provides real-time NSE Spot, Cash Equity, and Nifty Weekly Options (NFO)
LTPs via SmartWebSocketV2 + REST ltpData / getMarketData polling fallback,
with daily OpenAPIScripMaster.json caching and graceful offline degradation.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

try:
    import pyotp
except ImportError:  # pragma: no cover
    pyotp = None

try:
    from SmartApi import SmartConnect
    from SmartApi.smartWebSocketV2 import SmartWebSocketV2
except ImportError:  # pragma: no cover
    SmartConnect = None
    SmartWebSocketV2 = None


IST = ZoneInfo("Asia/Kolkata")
WORKSPACE = os.path.dirname(os.path.abspath(__file__))
LOGS_DIR = os.path.join(WORKSPACE, "logs")
SCRIP_MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"

PLACEHOLDER_VALUES = {
    "",
    "your_api_key_here",
    "your_angel_client_id",
    "your_4_digit_mpin",
    "your_totp_secret_key",
    "changeme",
}

DEFAULT_INDEX_CONTRACTS: Dict[str, Dict[str, Any]] = {
    "^NSEI": {
        "exchange": "NSE",
        "exchange_type": 1,
        "tradingsymbol": "Nifty 50",
        "token": "99926000",
        "lotsize": 1,
    },
    "^NSEBANK": {
        "exchange": "NSE",
        "exchange_type": 1,
        "tradingsymbol": "Nifty Bank",
        "token": "99926009",
        "lotsize": 1,
    },
}

INDEX_ALIASES: Dict[str, str] = {
    "^NSEI": "^NSEI",
    "NIFTY": "^NSEI",
    "NIFTY 50": "^NSEI",
    "NIFTY50": "^NSEI",
    "^NSEBANK": "^NSEBANK",
    "BANKNIFTY": "^NSEBANK",
    "NIFTY BANK": "^NSEBANK",
    "^INDIAVIX": "^INDIAVIX",
    "INDIA VIX": "^INDIAVIX",
    "INDIAVIX": "^INDIAVIX",
}


def now_ist() -> datetime.datetime:
    return datetime.datetime.now(IST)


def normalize_expiry_iso(expiry: Any) -> Optional[str]:
    """Normalize NSE/Angel expiry string or date to YYYY-MM-DD."""
    if expiry is None:
        return None
    if isinstance(expiry, datetime.datetime):
        return expiry.date().strftime("%Y-%m-%d")
    if isinstance(expiry, datetime.date):
        return expiry.strftime("%Y-%m-%d")
    raw = str(expiry).strip().upper()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d%b%Y", "%d/%m/%Y"):
        try:
            return datetime.datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _is_configured_value(val: Optional[str]) -> bool:
    if val is None:
        return False
    cleaned = str(val).strip()
    return bool(cleaned) and cleaned.lower() not in PLACEHOLDER_VALUES


def _exchange_type_for(exchange: str) -> int:
    ex = str(exchange or "").upper()
    if ex == "NFO":
        return 2
    if ex == "BSE":
        return 3
    if ex == "BFO":
        return 4
    if ex == "MCX":
        return 5
    return 1


class AngelFeed:
    """Thread-safe Angel One SmartAPI live LTP provider with WS + REST polling."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        client_id: Optional[str] = None,
        pin: Optional[str] = None,
        totp_secret: Optional[str] = None,
        logs_dir: str = LOGS_DIR,
    ) -> None:
        self.api_key = (api_key if api_key is not None else os.getenv("ANGEL_API_KEY", "")).strip()
        self.client_id = (client_id if client_id is not None else os.getenv("ANGEL_CLIENT_ID", "")).strip()
        self.pin = (pin if pin is not None else os.getenv("ANGEL_PIN", "")).strip()
        self.totp_secret = (totp_secret if totp_secret is not None else os.getenv("ANGEL_TOTP_SECRET", "")).strip()
        self.logs_dir = logs_dir

        self._lock = threading.RLock()
        self._stop_event = threading.Event()

        self._smart: Any = None
        self._jwt_token: Optional[str] = None
        self._refresh_token: Optional[str] = None
        self._feed_token: Optional[str] = None
        self._login_date_ist: Optional[str] = None
        self._last_auth_ts: float = 0.0

        self._ws: Any = None
        self._ws_thread: Optional[threading.Thread] = None
        self._poll_thread: Optional[threading.Thread] = None
        self._ws_connected: bool = False
        self._status: str = "DISCONNECTED"  # CONNECTED | AUTHENTICATED | DISCONNECTED | ERROR
        self._error: Optional[str] = None
        self._started: bool = False

        # Scrip master indices
        self._scrip_loaded_date: Optional[str] = None
        self._token_meta: Dict[str, Dict[str, Any]] = {}
        self._eq_by_symbol: Dict[str, Dict[str, Any]] = {}
        self._opt_by_key: Dict[Tuple[str, int, str], Dict[str, Any]] = {}
        self._opt_expiries: List[str] = []
        self._idx_by_key: Dict[str, Dict[str, Any]] = dict(DEFAULT_INDEX_CONTRACTS)

        # Live LTP cache keyed by token
        self._ticks: Dict[str, Dict[str, Any]] = {}
        self._subscribed: Dict[int, set] = {1: set(), 2: set()}
        self._last_tick_ts: float = 0.0
        self._last_tick_ist: Optional[str] = None
        self._last_sync_fetch_ts: Dict[str, float] = {}
        self._last_rest_poll_error: Optional[str] = None

    # ------------------------------------------------------------------
    # Credential & Health Checks
    # ------------------------------------------------------------------

    def is_configured(self) -> bool:
        return all(
            _is_configured_value(v)
            for v in (self.api_key, self.client_id, self.pin, self.totp_secret)
        )

    def is_connected(self) -> bool:
        with self._lock:
            return bool(self._smart is not None and self._jwt_token and self._status in ("CONNECTED", "AUTHENTICATED"))

    def status(self) -> Dict[str, Any]:
        with self._lock:
            tick_age: Optional[float] = None
            if self._last_tick_ts > 0:
                tick_age = round(max(0.0, time.time() - self._last_tick_ts), 1)
            connected = self.is_connected()
            return {
                "configured": self.is_configured(),
                "sdk_available": SmartConnect is not None and pyotp is not None,
                "connected": connected,
                "ws_connected": self._ws_connected,
                "status": self._status,
                "data_source": "ANGEL_SMARTAPI_LIVE" if connected else "FALLBACK_BS",
                "last_tick_ist": self._last_tick_ist,
                "tick_age_sec": tick_age,
                "subscribed_tokens": sum(len(s) for s in self._subscribed.values()),
                "cached_ticks": len(self._ticks),
                "scrip_master_date": self._scrip_loaded_date,
                "scrip_contracts": {
                    "nse_eq": len(self._eq_by_symbol),
                    "nifty_opt": len(self._opt_by_key),
                },
                "error": self._error,
            }

    # ------------------------------------------------------------------
    # Scrip Master Download & Indexing
    # ------------------------------------------------------------------

    def _scrip_cache_path(self, ist_date: Optional[str] = None) -> str:
        day = ist_date or now_ist().strftime("%Y%m%d")
        return os.path.join(self.logs_dir, f"scrip_master_{day}.json")

    def ensure_scrip_master(self, force_download: bool = False) -> bool:
        today_str = now_ist().strftime("%Y%m%d")
        with self._lock:
            if not force_download and self._scrip_loaded_date == today_str and self._token_meta:
                return True

        os.makedirs(self.logs_dir, exist_ok=True)
        cache_path = self._scrip_cache_path(today_str)

        raw_rows: Optional[List[Dict[str, Any]]] = None
        if not force_download and os.path.isfile(cache_path) and os.path.getsize(cache_path) > 100000:
            try:
                with open(cache_path, "r", encoding="utf-8") as fh:
                    raw_rows = json.load(fh)
            except (OSError, ValueError):
                raw_rows = None

        if raw_rows is None:
            tmp_path = cache_path + ".tmp"
            try:
                req = urllib.request.Request(
                    SCRIP_MASTER_URL,
                    headers={"User-Agent": "Mozilla/5.0"},
                )
                with urllib.request.urlopen(req, timeout=35) as resp:
                    payload = resp.read()
                parsed = json.loads(payload.decode("utf-8", "replace"))
                if not isinstance(parsed, list) or len(parsed) < 1000:
                    raise ValueError("Unexpected OpenAPIScripMaster payload")
                with open(tmp_path, "wb") as fh:
                    fh.write(payload)
                os.replace(tmp_path, cache_path)
                raw_rows = parsed
            except Exception as exc:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                # Try any latest existing local cache as backup
                fallback = self._find_latest_local_scrip_file()
                if fallback:
                    try:
                        with open(fallback, "r", encoding="utf-8") as fh:
                            raw_rows = json.load(fh)
                    except (OSError, ValueError):
                        raw_rows = None
                if raw_rows is None:
                    with self._lock:
                        self._error = f"ScripMaster load failed: {exc}"
                    return False

        self.load_scrip_rows(raw_rows, loaded_date=today_str)
        return True

    def _find_latest_local_scrip_file(self) -> Optional[str]:
        if not os.path.isdir(self.logs_dir):
            return None
        files = sorted(
            (
                os.path.join(self.logs_dir, f)
                for f in os.listdir(self.logs_dir)
                if re.match(r"^scrip_master_\d{8}\.json$", f)
            ),
            reverse=True,
        )
        return files[0] if files else None

    def load_scrip_rows(self, rows: List[Dict[str, Any]], loaded_date: Optional[str] = None) -> None:
        """Index ScripMaster rows into lightweight O(1) lookup tables."""
        token_meta: Dict[str, Dict[str, Any]] = {}
        eq_by_sym: Dict[str, Dict[str, Any]] = {}
        opt_by_key: Dict[Tuple[str, int, str], Dict[str, Any]] = {}
        expiries_set = set()
        idx_by_key: Dict[str, Dict[str, Any]] = dict(DEFAULT_INDEX_CONTRACTS)

        for row in rows:
            exch = str(row.get("exch_seg") or "").upper()
            token = str(row.get("token") or "").strip()
            symbol = str(row.get("symbol") or "").strip()
            if not token or not symbol or exch not in ("NSE", "NFO"):
                continue

            inst = str(row.get("instrumenttype") or "").upper()
            name = str(row.get("name") or "").strip().upper()
            try:
                lotsize = max(1, int(float(row.get("lotsize") or 1)))
            except (TypeError, ValueError):
                lotsize = 1

            meta = {
                "exchange": exch,
                "exchange_type": _exchange_type_for(exch),
                "tradingsymbol": symbol,
                "token": token,
                "lotsize": lotsize,
            }

            if exch == "NSE":
                sym_upper = symbol.upper()
                if sym_upper.endswith("-EQ"):
                    base = sym_upper[:-3]
                    eq_by_sym[base] = meta
                    token_meta[token] = meta
                elif inst == "AMXIDX":
                    token_meta[token] = meta
                    if token == "99926000" or sym_upper == "NIFTY 50":
                        idx_by_key["^NSEI"] = meta
                    elif token == "99926009" or sym_upper == "NIFTY BANK":
                        idx_by_key["^NSEBANK"] = meta
                    elif sym_upper in ("INDIA VIX", "INDIAVIX"):
                        idx_by_key["^INDIAVIX"] = meta

            elif exch == "NFO" and inst == "OPTIDX" and name == "NIFTY":
                exp_iso = normalize_expiry_iso(row.get("expiry"))
                if not exp_iso:
                    continue
                opt_type = "CE" if symbol.upper().endswith("CE") else ("PE" if symbol.upper().endswith("PE") else "")
                if not opt_type:
                    continue
                try:
                    strike_int = int(round(float(row.get("strike") or 0) / 100.0))
                except (TypeError, ValueError):
                    continue
                if strike_int <= 0:
                    continue
                opt_meta = {
                    **meta,
                    "expiry_iso": exp_iso,
                    "expiry": str(row.get("expiry") or "").upper(),
                    "strike": strike_int,
                    "option_type": opt_type,
                }
                opt_by_key[(exp_iso, strike_int, opt_type)] = opt_meta
                token_meta[token] = opt_meta
                expiries_set.add(exp_iso)

        with self._lock:
            self._token_meta = token_meta
            self._eq_by_symbol = eq_by_sym
            self._opt_by_key = opt_by_key
            self._opt_expiries = sorted(expiries_set)
            self._idx_by_key = idx_by_key
            self._scrip_loaded_date = loaded_date or now_ist().strftime("%Y%m%d")

    def lookup_spot_contract(self, symbol: str) -> Optional[Dict[str, Any]]:
        raw = str(symbol or "").strip().upper()
        alias = INDEX_ALIASES.get(raw)
        if alias:
            return self._idx_by_key.get(alias)
        # Try equity lookup (supports RELIANCE, RELIANCE.NS, RELIANCE-EQ)
        return self.lookup_equity_contract(symbol)

    def lookup_equity_contract(self, symbol: str) -> Optional[Dict[str, Any]]:
        self.ensure_scrip_master()
        cleaned = str(symbol or "").strip().upper()
        if cleaned.endswith(".NS"):
            cleaned = cleaned[:-3]
        if cleaned.endswith("-EQ"):
            cleaned = cleaned[:-3]
        with self._lock:
            return self._eq_by_symbol.get(cleaned)

    def lookup_option_contract(
        self,
        expiry: Any,
        strike: int,
        option_type: str,
    ) -> Optional[Dict[str, Any]]:
        self.ensure_scrip_master()
        exp_iso = normalize_expiry_iso(expiry)
        opt_type = str(option_type or "").strip().upper()
        if not exp_iso or opt_type not in ("CE", "PE"):
            return None
        with self._lock:
            exact = self._opt_by_key.get((exp_iso, int(strike), opt_type))
            if exact:
                return exact
            # If requested date was a trading holiday or slightly shifted, check +-1 day
            try:
                base_dt = datetime.datetime.strptime(exp_iso, "%Y-%m-%d").date()
                for delta in (-1, 1, -2, 2):
                    alt = (base_dt + datetime.timedelta(days=delta)).strftime("%Y-%m-%d")
                    hit = self._opt_by_key.get((alt, int(strike), opt_type))
                    if hit:
                        return hit
            except ValueError:
                pass
            return None

    # ------------------------------------------------------------------
    # Authentication & Lifecycle
    # ------------------------------------------------------------------

    def login(self) -> bool:
        if SmartConnect is None or pyotp is None:
            with self._lock:
                self._status = "DISCONNECTED"
                self._error = "smartapi-python or pyotp is not installed"
            return False

        if not self.is_configured():
            with self._lock:
                self._status = "DISCONNECTED"
                self._error = "Angel One credentials missing or placeholder in .env"
            return False

        try:
            smart = SmartConnect(api_key=self.api_key, timeout=10)
            totp_code = pyotp.TOTP(self.totp_secret.replace(" ", "")).now()
            session = smart.generateSession(self.client_id, self.pin, totp_code)
            if not isinstance(session, dict) or not session.get("status"):
                msg = (session or {}).get("message") if isinstance(session, dict) else "Login failed"
                with self._lock:
                    self._smart = None
                    self._jwt_token = None
                    self._status = "ERROR"
                    self._error = f"Angel login failed: {msg}"
                return False

            data = session.get("data") or {}
            jwt_token = data.get("jwtToken") or smart.access_token
            refresh_token = data.get("refreshToken")
            feed_token = smart.getfeedToken() or data.get("feedToken")
            if not jwt_token or not feed_token:
                with self._lock:
                    self._smart = None
                    self._jwt_token = None
                    self._status = "ERROR"
                    self._error = "Angel login missing jwtToken or feedToken"
                return False

            with self._lock:
                self._smart = smart
                self._jwt_token = jwt_token
                self._refresh_token = refresh_token
                self._feed_token = feed_token
                self._login_date_ist = now_ist().strftime("%Y-%m-%d")
                self._last_auth_ts = time.time()
                self._status = "AUTHENTICATED"
                self._error = None
            return True
        except Exception as exc:
            with self._lock:
                self._smart = None
                self._jwt_token = None
                self._status = "ERROR"
                self._error = f"Angel login error: {exc}"
            return False

    def _refresh_session_if_needed(self, force: bool = False) -> bool:
        today_iso = now_ist().strftime("%Y-%m-%d")
        with self._lock:
            need = force or self._smart is None or not self._jwt_token or self._login_date_ist != today_iso
            smart = self._smart
            refresh_tok = self._refresh_token
        if not need:
            return True

        if smart is not None and refresh_tok and not force:
            try:
                res = smart.renewAccessToken()
                if isinstance(res, dict) and res.get("status") and (res.get("data") or {}).get("jwtToken"):
                    new_jwt = res["data"]["jwtToken"]
                    with self._lock:
                        self._jwt_token = new_jwt if str(new_jwt).startswith("Bearer ") else f"Bearer {new_jwt}"
                        self._login_date_ist = today_iso
                        self._last_auth_ts = time.time()
                        self._error = None
                    return True
            except Exception:
                pass
        return self.login()

    def start(self) -> bool:
        """Start ScripMaster load, SmartAPI session, WebSocket stream, and 1.5s poll loop."""
        with self._lock:
            if self._started and self.is_connected():
                return True
            self._stop_event.clear()

        # Load scrip master in background if not yet cached today, or synchronously if fast local cache exists
        threading.Thread(target=self.ensure_scrip_master, name="angel-scrip-loader", daemon=True).start()

        if not self.is_configured():
            with self._lock:
                self._status = "DISCONNECTED"
                self._error = "Angel One credentials missing or placeholder in .env"
            return False

        if not self.login():
            return False

        # Subscribe default Nifty indices immediately
        for idx_key in ("^NSEI", "^NSEBANK"):
            contract = self._idx_by_key.get(idx_key)
            if contract:
                self.subscribe_contract(contract)

        with self._lock:
            self._started = True
            self._status = "CONNECTED"

        if self._poll_thread is None or not self._poll_thread.is_alive():
            self._poll_thread = threading.Thread(target=self._poll_loop, name="angel-rest-poller", daemon=True)
            self._poll_thread.start()

        if SmartWebSocketV2 is not None and (self._ws_thread is None or not self._ws_thread.is_alive()):
            self._ws_thread = threading.Thread(target=self._ws_runner, name="angel-ws-v2", daemon=True)
            self._ws_thread.start()

        return True

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            ws = self._ws
            self._started = False
            self._ws_connected = False
            self._status = "DISCONNECTED"
        if ws is not None:
            try:
                ws.close_connection()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Subscription & Tick Updates
    # ------------------------------------------------------------------

    def subscribe_contract(self, contract: Optional[Dict[str, Any]]) -> None:
        if not contract or not contract.get("token"):
            return
        token = str(contract["token"])
        exch_type = int(contract.get("exchange_type") or _exchange_type_for(contract.get("exchange", "NSE")))
        with self._lock:
            if token not in self._token_meta:
                self._token_meta[token] = dict(contract)
            already = token in self._subscribed.setdefault(exch_type, set())
            self._subscribed[exch_type].add(token)
            ws = self._ws
            ws_ok = self._ws_connected

        if not already and ws is not None and ws_ok:
            try:
                ws.subscribe(
                    f"sub-{exch_type}-{token}",
                    SmartWebSocketV2.LTP_MODE,
                    [{"exchangeType": exch_type, "tokens": [token]}],
                )
            except Exception:
                pass

    def _record_tick(
        self,
        token: str,
        ltp: float,
        source: str,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        if ltp is None or ltp <= 0:
            return None
        now_dt = now_ist()
        now_ts = time.time()
        ist_str = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")
        with self._lock:
            m = meta or self._token_meta.get(str(token), {})
            entry = {
                "token": str(token),
                "exchange": m.get("exchange") or "NSE",
                "tradingsymbol": m.get("tradingsymbol") or str(token),
                "lotsize": m.get("lotsize", 1),
                "ltp": round(float(ltp), 2),
                "ts": now_ts,
                "updated_ist": ist_str,
                "source": source,
            }
            self._ticks[str(token)] = entry
            self._last_tick_ts = now_ts
            self._last_tick_ist = ist_str
            return dict(entry)

    # ------------------------------------------------------------------
    # WebSocket Stream Runner
    # ------------------------------------------------------------------

    def _ws_runner(self) -> None:
        while not self._stop_event.is_set():
            if not self._refresh_session_if_needed():
                self._stop_event.wait(10.0)
                continue

            with self._lock:
                jwt_token = self._jwt_token
                api_key = self.api_key
                client_id = self.client_id
                feed_token = self._feed_token

            if not (jwt_token and api_key and client_id and feed_token):
                self._stop_event.wait(5.0)
                continue

            try:
                sws = SmartWebSocketV2(
                    jwt_token,
                    api_key,
                    client_id,
                    feed_token,
                    max_retry_attempt=3,
                    retry_strategy=1,
                    retry_delay=5,
                    retry_multiplier=2,
                    retry_duration=30,
                )

                def _on_open(wsapp: Any) -> None:
                    with self._lock:
                        self._ws_connected = True
                        self._status = "CONNECTED"
                        self._error = None
                        token_list = [
                            {"exchangeType": et, "tokens": sorted(toks)}
                            for et, toks in self._subscribed.items()
                            if toks
                        ]
                    if token_list:
                        try:
                            sws.subscribe("init-stream", SmartWebSocketV2.LTP_MODE, token_list)
                        except Exception:
                            pass

                def _on_data(wsapp: Any, message: Dict[str, Any]) -> None:
                    if not isinstance(message, dict):
                        return
                    tok = str(message.get("token") or "").strip()
                    raw_ltp = message.get("last_traded_price")
                    if tok and raw_ltp is not None:
                        try:
                            ltp_inr = float(raw_ltp) / 100.0
                        except (TypeError, ValueError):
                            return
                        self._record_tick(tok, ltp_inr, source="ANGEL_WS")

                def _on_error(*args: Any) -> None:
                    msg = str(args[-1]) if args else "WebSocket error"
                    with self._lock:
                        self._ws_connected = False
                        self._last_rest_poll_error = msg

                def _on_close(*args: Any) -> None:
                    with self._lock:
                        self._ws_connected = False

                sws.on_open = _on_open
                sws.on_data = _on_data
                sws.on_error = _on_error
                sws.on_close = _on_close
                with self._lock:
                    self._ws = sws

                sws.connect()
            except Exception as exc:
                with self._lock:
                    self._ws_connected = False
                    self._last_rest_poll_error = str(exc)

            if not self._stop_event.is_set():
                self._stop_event.wait(5.0)

    # ------------------------------------------------------------------
    # REST Polling Fallback (1-2s Refresh)
    # ------------------------------------------------------------------

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            self._poll_subscribed_once()
            self._stop_event.wait(1.5)

    def _poll_subscribed_once(self) -> None:
        if not self.is_connected():
            return
        now_ts = time.time()
        with self._lock:
            smart = self._smart
            # Only poll tokens missing fresh WS ticks (> 2.5s old)
            exch_tokens: Dict[str, List[str]] = {}
            for exch_type, toks in self._subscribed.items():
                exch_name = "NFO" if exch_type == 2 else "NSE"
                stale = [
                    t for t in sorted(toks)
                    if (now_ts - (self._ticks.get(t, {}).get("ts") or 0.0)) >= 2.2
                ]
                if stale:
                    exch_tokens[exch_name] = stale[:45]

        if not smart or not exch_tokens:
            return

        try:
            res = smart.getMarketData("LTP", exch_tokens)
            if isinstance(res, dict) and res.get("status"):
                fetched = ((res.get("data") or {}).get("fetched")) or []
                for item in fetched:
                    tok = str(item.get("symbolToken") or "").strip()
                    ltp = item.get("ltp")
                    if tok and ltp is not None:
                        self._record_tick(tok, float(ltp), source="ANGEL_REST")
                return
            err_code = str((res or {}).get("errorcode") or "")
            if err_code in ("AB1010", "AG8001", "AG8002"):
                self._refresh_session_if_needed(force=True)
        except Exception as exc:
            with self._lock:
                self._last_rest_poll_error = str(exc)

    def _fetch_single_ltp_sync(self, contract: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not self._refresh_session_if_needed():
            return None
        token = str(contract["token"])
        now_ts = time.time()
        with self._lock:
            cached = self._ticks.get(token)
            if cached and (now_ts - cached["ts"]) <= 2.5:
                return dict(cached)
            last_req = self._last_sync_fetch_ts.get(token, 0.0)
            if now_ts - last_req < 0.8 and cached:
                return dict(cached)
            self._last_sync_fetch_ts[token] = now_ts
            smart = self._smart

        if smart is None:
            return None

        try:
            res = smart.ltpData(contract["exchange"], contract["tradingsymbol"], token)
            if isinstance(res, dict) and res.get("status"):
                ltp_val = (res.get("data") or {}).get("ltp")
                if ltp_val is not None:
                    return self._record_tick(token, float(ltp_val), source="ANGEL_REST", meta=contract)
            err_code = str((res or {}).get("errorcode") or "")
            if err_code in ("AB1010", "AG8001", "AG8002") and self._refresh_session_if_needed(force=True):
                res = self._smart.ltpData(contract["exchange"], contract["tradingsymbol"], token)
                if isinstance(res, dict) and res.get("status"):
                    ltp_val = (res.get("data") or {}).get("ltp")
                    if ltp_val is not None:
                        return self._record_tick(token, float(ltp_val), source="ANGEL_REST", meta=contract)
        except Exception as exc:
            with self._lock:
                self._last_rest_poll_error = str(exc)
        with self._lock:
            cached = self._ticks.get(token)
            return dict(cached) if cached else None

    # ------------------------------------------------------------------
    # Public Quote Getters
    # ------------------------------------------------------------------

    def get_ltp_for_contract(self, contract: Optional[Dict[str, Any]], max_age_sec: float = 3.0) -> Optional[Dict[str, Any]]:
        if not contract or not contract.get("token") or not self.is_connected():
            return None
        self.subscribe_contract(contract)
        token = str(contract["token"])
        now_ts = time.time()
        with self._lock:
            cached = self._ticks.get(token)
            if cached and (now_ts - cached["ts"]) <= max_age_sec:
                out = dict(cached)
                out["age_sec"] = round(now_ts - cached["ts"], 1)
                return out
        fetched = self._fetch_single_ltp_sync(contract)
        if fetched:
            fetched["age_sec"] = round(max(0.0, time.time() - fetched["ts"]), 1)
        return fetched

    def get_spot_ltp(self, symbol: str = "^NSEI") -> Optional[Dict[str, Any]]:
        if not self.is_connected():
            return None
        contract = self.lookup_spot_contract(symbol)
        return self.get_ltp_for_contract(contract)

    def get_equity_ltp(self, symbol: str) -> Optional[Dict[str, Any]]:
        if not self.is_connected():
            return None
        contract = self.lookup_equity_contract(symbol)
        return self.get_ltp_for_contract(contract)

    def get_option_ltp(
        self,
        strike: int,
        option_type: str,
        expiry: Optional[Any] = None,
    ) -> Optional[Dict[str, Any]]:
        if not self.is_connected() or expiry is None:
            return None
        contract = self.lookup_option_contract(expiry, strike, option_type)
        return self.get_ltp_for_contract(contract)


# Singleton instance used by FastAPI ui_api.py
_GLOBAL_FEED: Optional[AngelFeed] = None
_GLOBAL_LOCK = threading.Lock()


def get_angel_feed() -> AngelFeed:
    global _GLOBAL_FEED
    with _GLOBAL_LOCK:
        if _GLOBAL_FEED is None:
            _GLOBAL_FEED = AngelFeed()
        return _GLOBAL_FEED
