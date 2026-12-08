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

HEAVYWEIGHT_SYMBOLS: Tuple[str, ...] = (
    "HDFCBANK-EQ",
    "RELIANCE-EQ",
    "ICICIBANK-EQ",
    "INFY-EQ",
    "TCS-EQ",
)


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
        self._nifty_futures: List[Dict[str, Any]] = []
        self._idx_by_key: Dict[str, Dict[str, Any]] = dict(DEFAULT_INDEX_CONTRACTS)

        # Live LTP cache keyed by token
        self._ticks: Dict[str, Dict[str, Any]] = {}
        self._subscribed: Dict[int, set] = {1: set(), 2: set()}
        self._last_tick_ts: float = 0.0
        self._last_tick_ist: Optional[str] = None
        self._last_sync_fetch_ts: Dict[str, float] = {}
        self._last_rest_poll_error: Optional[str] = None

        # Cached snapshots for confluence breadth & Futures VWAP/volume (non-blocking)
        self._full_snapshot_cache: Dict[str, Any] = {"ts": 0.0, "data": {}}
        self._fut_candles_cache: Dict[str, Any] = {"ts": 0.0, "token": None, "data": {}}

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
                    "nifty_fut": len(self._nifty_futures),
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
        nifty_futs: List[Dict[str, Any]] = []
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

            elif exch == "NFO" and inst == "FUTIDX" and name == "NIFTY":
                exp_iso = normalize_expiry_iso(row.get("expiry"))
                if not exp_iso:
                    continue
                fut_meta = {
                    **meta,
                    "expiry_iso": exp_iso,
                    "expiry": str(row.get("expiry") or "").upper(),
                }
                nifty_futs.append(fut_meta)
                token_meta[token] = fut_meta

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

        nifty_futs.sort(key=lambda x: (x["expiry_iso"], x["tradingsymbol"]))
        with self._lock:
            self._token_meta = token_meta
            self._eq_by_symbol = eq_by_sym
            self._opt_by_key = opt_by_key
            self._opt_expiries = sorted(expiries_set)
            self._nifty_futures = nifty_futs
            self._idx_by_key = idx_by_key
            self._scrip_loaded_date = loaded_date or now_ist().strftime("%Y%m%d")

    def get_nifty_futures_contract(self, ref_date: Optional[datetime.date] = None) -> Optional[Dict[str, Any]]:
        """Auto-resolve nearest active Nifty 50 monthly Futures contract from ScripMaster."""
        self.ensure_scrip_master()
        today_iso = (ref_date or now_ist().date()).isoformat()
        with self._lock:
            futs = list(self._nifty_futures)
        if not futs:
            return None
        active = [f for f in futs if f["expiry_iso"] >= today_iso]
        return dict(active[0] if active else futs[-1])

    def get_heavyweight_tokens(self) -> Dict[str, Dict[str, Any]]:
        """Resolve Nifty 50 heavyweight equity tokens + Bank Nifty index contract."""
        self.ensure_scrip_master()
        resolved: Dict[str, Dict[str, Any]] = {}
        with self._lock:
            bn = self._idx_by_key.get("^NSEBANK")
            if bn:
                resolved["^NSEBANK"] = dict(bn)
            for sym in HEAVYWEIGHT_SYMBOLS:
                base = sym[:-3] if sym.endswith("-EQ") else sym
                contract = self._eq_by_symbol.get(base)
                if contract:
                    resolved[sym] = dict(contract)
        return resolved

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

        # Load scrip master and subscribe Futures + heavyweights in background
        def _bootstrap_scrip_and_subs() -> None:
            if self.ensure_scrip_master():
                self._subscribe_confluence_contracts()

        threading.Thread(target=_bootstrap_scrip_and_subs, name="angel-scrip-loader", daemon=True).start()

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

    def _fetch_single_ltp_sync(self, contract: Dict[str, Any], force: bool = False) -> Optional[Dict[str, Any]]:
        if not self._refresh_session_if_needed():
            return None
        token = str(contract["token"])
        now_ts = time.time()
        with self._lock:
            cached = self._ticks.get(token)
            if (not force) and cached and (now_ts - cached["ts"]) <= 2.5:
                return dict(cached)
            last_req = self._last_sync_fetch_ts.get(token, 0.0)
            if (not force) and now_ts - last_req < 0.8 and cached:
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
        force = max_age_sec <= 0
        now_ts = time.time()
        if not force:
            with self._lock:
                cached = self._ticks.get(token)
                if cached and (now_ts - cached["ts"]) <= max_age_sec:
                    out = dict(cached)
                    out["age_sec"] = round(now_ts - cached["ts"], 1)
                    return out
        fetched = self._fetch_single_ltp_sync(contract, force=force)
        if fetched:
            fetched["age_sec"] = round(max(0.0, time.time() - fetched["ts"]), 1)
        return fetched

    def get_spot_ltp(self, symbol: str = "^NSEI", max_age_sec: float = 3.0) -> Optional[Dict[str, Any]]:
        if not self.is_connected():
            return None
        contract = self.lookup_spot_contract(symbol)
        return self.get_ltp_for_contract(contract, max_age_sec=max_age_sec)

    def get_equity_ltp(self, symbol: str, max_age_sec: float = 3.0) -> Optional[Dict[str, Any]]:
        if not self.is_connected():
            return None
        contract = self.lookup_equity_contract(symbol)
        return self.get_ltp_for_contract(contract, max_age_sec=max_age_sec)

    def get_option_ltp(
        self,
        strike: int,
        option_type: str,
        expiry: Optional[Any] = None,
        max_age_sec: float = 3.0,
    ) -> Optional[Dict[str, Any]]:
        if not self.is_connected() or expiry is None:
            return None
        contract = self.lookup_option_contract(expiry, strike, option_type)
        return self.get_ltp_for_contract(contract, max_age_sec=max_age_sec)

    # ------------------------------------------------------------------
    # Confluence Helpers: Futures VWAP/Volume & Heavyweight Breadth
    # ------------------------------------------------------------------

    def _subscribe_confluence_contracts(self) -> None:
        fut = self.get_nifty_futures_contract()
        if fut:
            self.subscribe_contract(fut)
        for c in self.get_heavyweight_tokens().values():
            self.subscribe_contract(c)

    def get_confluence_market_snapshot(self, force: bool = False) -> Dict[str, Any]:
        """
        Fetch cached FULL quotes (ltp, prev close, % change, exchange avgPrice, tradeVolume)
        for active Nifty Futures, Bank Nifty, and the 5 Nifty heavyweights.
        Overlays real-time WebSocket tick LTPs in O(1) without slowing the 2s loop.
        """
        if not self.is_connected():
            return {"available": False, "futures": None, "quotes": {}}

        now_ts = time.time()
        with self._lock:
            cached = self._full_snapshot_cache
            if not force and cached["data"] and (now_ts - cached["ts"]) < 15.0:
                snap = {k: dict(v) for k, v in cached["data"].get("quotes", {}).items()}
                fut_meta = cached["data"].get("futures")
                return self._overlay_ws_ticks_on_snapshot(fut_meta, snap)

        fut = self.get_nifty_futures_contract()
        hw = self.get_heavyweight_tokens()
        self._subscribe_confluence_contracts()

        exch_tokens: Dict[str, List[str]] = {"NSE": [], "NFO": []}
        key_by_token: Dict[str, str] = {}
        if fut:
            exch_tokens["NFO"].append(fut["token"])
            key_by_token[fut["token"]] = "NIFTY_FUT"
        for k, contract in hw.items():
            tok = str(contract["token"])
            exch_tokens["NSE"].append(tok)
            key_by_token[tok] = k
        if not exch_tokens["NFO"]:
            exch_tokens.pop("NFO", None)
        if not exch_tokens["NSE"]:
            exch_tokens.pop("NSE", None)

        if not exch_tokens or not self._refresh_session_if_needed():
            return {"available": False, "futures": fut, "quotes": {}}

        quotes: Dict[str, Dict[str, Any]] = {}
        try:
            with self._lock:
                smart = self._smart
            res = smart.getMarketData("FULL", exch_tokens) if smart else None
            if isinstance(res, dict) and res.get("status"):
                for item in ((res.get("data") or {}).get("fetched") or []):
                    tok = str(item.get("symbolToken") or "").strip()
                    key = key_by_token.get(tok)
                    if not key:
                        continue
                    ltp = float(item.get("ltp") or 0.0)
                    prev_close = float(item.get("close") or 0.0)
                    avg_px = float(item.get("avgPrice") or 0.0)
                    pct = item.get("percentChange")
                    if pct is None and prev_close > 0 and ltp > 0:
                        pct = round((ltp / prev_close - 1.0) * 100.0, 2)
                    quotes[key] = {
                        "key": key,
                        "token": tok,
                        "tradingsymbol": item.get("tradingSymbol") or key,
                        "ltp": round(ltp, 2),
                        "prev_close": round(prev_close, 2) if prev_close > 0 else None,
                        "avg_price": round(avg_px, 2) if avg_px > 0 else None,
                        "pct_change": float(pct) if pct is not None else 0.0,
                        "volume": int(item.get("tradeVolume") or 0),
                    }
                    if ltp > 0:
                        self._record_tick(tok, ltp, source="ANGEL_FULL")
            if quotes:
                with self._lock:
                    self._full_snapshot_cache = {"ts": now_ts, "data": {"futures": fut, "quotes": quotes}}
                return self._overlay_ws_ticks_on_snapshot(fut, {k: dict(v) for k, v in quotes.items()})
        except Exception as exc:
            with self._lock:
                self._last_rest_poll_error = str(exc)

        return {"available": False, "futures": fut, "quotes": quotes}

    def _overlay_ws_ticks_on_snapshot(
        self, fut_meta: Optional[Dict[str, Any]], quotes: Dict[str, Dict[str, Any]]
    ) -> Dict[str, Any]:
        with self._lock:
            for key, q in quotes.items():
                tok = str(q.get("token") or "")
                t = self._ticks.get(tok)
                if t and t.get("ltp") and t["ltp"] > 0:
                    live_ltp = round(float(t["ltp"]), 2)
                    q["ltp"] = live_ltp
                    pc = q.get("prev_close")
                    if pc and pc > 0:
                        q["pct_change"] = round((live_ltp / pc - 1.0) * 100.0, 2)
        return {"available": bool(quotes), "futures": fut_meta, "quotes": quotes}

    def get_nifty_futures_intraday(
        self,
        breakout_hhmm: Optional[str] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """
        Compute live Nifty Futures VWAP & Volume Ratio from Angel One 5-minute
        NFO Futures candles (`getCandleData`), cached 30s to keep endpoints fast.
        """
        fut = self.get_nifty_futures_contract()
        if not fut or not self.is_connected():
            return {"available": False, "futures_contract": fut}

        now_ts = time.time()
        with self._lock:
            cached = self._fut_candles_cache
            use_cached = (
                not force
                and cached["token"] == fut["token"]
                and cached["data"]
                and (now_ts - cached["ts"]) < 30.0
            )
            bundle = dict(cached["data"]) if use_cached else None

        if bundle is None:
            bundle = self._fetch_futures_candles_bundle(fut)
            if bundle.get("bars"):
                with self._lock:
                    self._fut_candles_cache = {"ts": now_ts, "token": fut["token"], "data": bundle}

        bars = bundle.get("bars") or []
        snap = self.get_confluence_market_snapshot()
        fut_q = (snap.get("quotes") or {}).get("NIFTY_FUT") or {}
        fut_ltp = fut_q.get("ltp")
        if fut_ltp is None and bars:
            fut_ltp = round(float(bars[-1]["c"]), 2)

        vwap = bundle.get("vwap")
        if (vwap is None or vwap <= 0) and fut_q.get("avg_price"):
            vwap = fut_q["avg_price"]

        or_bars = [b for b in bars if b["time_ist"] < "09:30"]
        or_vols = [b["v"] for b in or_bars if b["v"] > 0]
        if or_vols:
            avg_or_vol = sum(or_vols) / float(len(or_vols))
        else:
            all_vols = [b["v"] for b in bars if b["v"] > 0]
            avg_or_vol = (sum(all_vols) / float(len(all_vols))) if all_vols else None

        target_bar = None
        if breakout_hhmm and bars:
            target_bar = next((b for b in bars if b["end_hhmm"] == breakout_hhmm), None)
        if target_bar is None and bars:
            target_bar = bars[-1]

        vol_ratio: Optional[float] = None
        if target_bar and avg_or_vol and avg_or_vol > 0 and target_bar["v"] > 0:
            vol_ratio = round(target_bar["v"] / avg_or_vol, 2)

        return {
            "available": bool(fut_ltp and vwap),
            "futures_contract": fut,
            "session_date": bundle.get("session_date"),
            "futures_ltp": round(float(fut_ltp), 2) if fut_ltp else None,
            "futures_vwap": round(float(vwap), 2) if vwap else None,
            "futures_avg_or_vol": int(round(avg_or_vol)) if avg_or_vol else None,
            "futures_bar_vol": int(target_bar["v"]) if target_bar else None,
            "futures_vol_ratio": vol_ratio,
        }

    def _fetch_futures_candles_bundle(self, fut: Dict[str, Any]) -> Dict[str, Any]:
        if not self._refresh_session_if_needed():
            return {"bars": [], "vwap": None, "session_date": None}

        now = now_ist()
        from_dt = (now - datetime.timedelta(days=5)).strftime("%Y-%m-%d 09:15")
        to_dt = now.strftime("%Y-%m-%d 15:30")
        try:
            with self._lock:
                smart = self._smart
            res = smart.getCandleData({
                "exchange": "NFO",
                "symboltoken": str(fut["token"]),
                "interval": "FIVE_MINUTE",
                "fromdate": from_dt,
                "todate": to_dt,
            }) if smart else None
        except Exception as exc:
            with self._lock:
                self._last_rest_poll_error = str(exc)
            return {"bars": [], "vwap": None, "session_date": None}

        rows = (res or {}).get("data") if isinstance(res, dict) and res.get("status") else None
        if not rows:
            return {"bars": [], "vwap": None, "session_date": None}

        parsed: List[Dict[str, Any]] = []
        for r in rows:
            if not isinstance(r, (list, tuple)) or len(r) < 6:
                continue
            try:
                dt = datetime.datetime.fromisoformat(str(r[0])).astimezone(IST)
                if not (datetime.time(9, 15) <= dt.time() < datetime.time(15, 30)):
                    continue
                parsed.append({
                    "dt": dt,
                    "date": dt.date().isoformat(),
                    "time_ist": dt.strftime("%H:%M"),
                    "end_hhmm": (dt + datetime.timedelta(minutes=5)).strftime("%H:%M IST"),
                    "o": float(r[1]),
                    "h": float(r[2]),
                    "l": float(r[3]),
                    "c": float(r[4]),
                    "v": int(r[5] or 0),
                })
            except (TypeError, ValueError):
                continue

        if not parsed:
            return {"bars": [], "vwap": None, "session_date": None}

        latest_date = parsed[-1]["date"]
        sess_bars = [b for b in parsed if b["date"] == latest_date]
        cum_pv = 0.0
        cum_v = 0
        for b in sess_bars:
            if b["v"] > 0:
                typ = (b["h"] + b["l"] + b["c"]) / 3.0
                cum_pv += typ * b["v"]
                cum_v += b["v"]
        vwap = round(cum_pv / cum_v, 2) if cum_v > 0 else None
        return {"bars": sess_bars, "vwap": vwap, "session_date": latest_date}


# Singleton instance used by FastAPI ui_api.py
_GLOBAL_FEED: Optional[AngelFeed] = None
_GLOBAL_LOCK = threading.Lock()


def get_angel_feed() -> AngelFeed:
    global _GLOBAL_FEED
    with _GLOBAL_LOCK:
        if _GLOBAL_FEED is None:
            _GLOBAL_FEED = AngelFeed()
        return _GLOBAL_FEED
