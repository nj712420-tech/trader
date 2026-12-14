#!/home/dtp202505-u03/nse_trading/.ui_venv/bin/python3
"""
NSE Confluence & Anti-False-Positive Guardrail Engine
======================================================
Zero paid APIs — combines live Angel One SmartAPI data (Nifty Futures VWAP &
Volume, Heavyweights & Bank Nifty breadth) with local Python multi-timeframe
(15m EMA-20), structural level (PDH / PDL / 500-pt Grid Room-to-Run), Midday
Chop-Zone, and Time Machine calculations into a single weighted 0-100 score.
"""

from __future__ import annotations

import datetime
import math
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import nse_nifty_options as nno


IST = ZoneInfo("Asia/Kolkata")
MIDDAY_START = datetime.time(11, 30)
MIDDAY_END = datetime.time(13, 15)

HEAVYWEIGHT_LABELS = {
    "HDFCBANK-EQ": "HDFCBANK",
    "RELIANCE-EQ": "RELIANCE",
    "ICICIBANK-EQ": "ICICIBANK",
    "INFY-EQ": "INFY",
    "TCS-EQ": "TCS",
}


def is_midday_chop(now_dt: Optional[datetime.datetime] = None) -> bool:
    """Soft caution window: 11:30–13:15 IST (no hard block; raises volume bar to 1.8x)."""
    t = (now_dt or datetime.datetime.now(IST)).astimezone(IST).time()
    return MIDDAY_START <= t < MIDDAY_END


# ---------------------------------------------------------------------------
# Non-lagging 15m MTF EMA-20 & PDH / PDL / 500-pt Room-to-Run
# ---------------------------------------------------------------------------

def aggregate_15m_closes(bars_5m: List[Dict[str, Any]]) -> List[float]:
    """Aggregate regular-session 5m bars into 15-minute closes without lookahead."""
    buckets: Dict[Tuple[str, int], float] = {}
    for b in bars_5m:
        dt = b.get("dt")
        if dt is None:
            continue
        mins = dt.hour * 60 + dt.minute - (9 * 60 + 15)
        if mins < 0 or mins >= 375:
            continue
        slot_15 = mins // 15
        buckets[(dt.date().isoformat(), slot_15)] = float(b["c"])
    return [buckets[k] for k in sorted(buckets)]


def compute_mtf_15m_ema20(
    bars_5m: List[Dict[str, Any]],
    current_price: float,
    direction: str = "BULLISH",
) -> Tuple[Optional[float], bool]:
    """
    Non-lagging 15m EMA-20 comparison: uses historical 15m closes + live spot directly
    so entries are not delayed waiting for the current 15m candle to close.
    """
    closes_15 = aggregate_15m_closes(bars_5m)
    if not closes_15:
        return None, True
    # Replace final partial 15m bucket close with real-time price for zero lag
    series = list(closes_15[:-1]) + [float(current_price)]
    ema15 = nno.compute_ema(series, period=20)
    if ema15 is None:
        return None, True
    aligned = (
        float(current_price) >= ema15
        if direction.upper() == "BULLISH"
        else float(current_price) <= ema15
    )
    return round(ema15, 2), aligned


def compute_pdh_pdl_levels(
    bars_5m: List[Dict[str, Any]],
    session_date: Optional[str] = None,
) -> Tuple[Optional[float], Optional[float]]:
    """Extract Previous Day High (PDH) and Previous Day Low (PDL) from multi-day bars."""
    if not bars_5m:
        return None, None
    dates = sorted({b["dt"].date().isoformat() for b in bars_5m if b.get("dt") is not None})
    if not dates:
        return None, None
    cur_date = session_date or dates[-1]
    prev_dates = [d for d in dates if d < cur_date]
    if not prev_dates:
        return None, None
    prev_day = prev_dates[-1]
    prev_bars = [b for b in bars_5m if b.get("dt") and b["dt"].date().isoformat() == prev_day]
    if not prev_bars:
        return None, None
    pdh = round(max(float(b["h"]) for b in prev_bars), 2)
    pdl = round(min(float(b["l"]) for b in prev_bars), 2)
    return pdh, pdl


def check_room_to_run(
    spot: float,
    stop_spot: float,
    direction: str,
    pdh: Optional[float],
    pdl: Optional[float],
    is_index: bool = True,
) -> Dict[str, Any]:
    """
    Verify at least 1R of unobstructed room before hitting PDH/PDL or nearest 500-pt
    round level (index). Flags NEAR_RESISTANCE / NEAR_SUPPORT cleanly.
    """
    px = float(spot)
    risk_1r = max(1.0 if is_index else max(0.05, px * 0.0005), abs(px - float(stop_spot)))
    bull = direction.upper() == "BULLISH"
    levels: List[Tuple[str, float]] = []

    if pdh is not None:
        levels.append(("PDH", float(pdh)))
    if pdl is not None:
        levels.append(("PDL", float(pdl)))

    if is_index:
        lower_500 = math.floor(px / 500.0) * 500.0
        upper_500 = math.ceil(px / 500.0) * 500.0
        if abs(upper_500 - px) < 1e-6:
            upper_500 += 500.0
        if abs(px - lower_500) < 1e-6:
            lower_500 -= 500.0
        levels.append((f"{int(upper_500)}", upper_500))
        levels.append((f"{int(lower_500)}", lower_500))

    min_buf = max(2.0 if is_index else px * 0.0005, 0.01)
    if bull:
        ahead = [(lbl, val) for lbl, val in levels if val > px + min_buf]
        if not ahead:
            return {"room_to_run_ok": True, "room_r": None, "nearest_level": None, "flag": None}
        nearest_lbl, nearest_val = min(ahead, key=lambda x: x[1] - px)
        dist = round(nearest_val - px, 2)
        room_r = round(dist / risk_1r, 2)
        ok = dist >= risk_1r
        return {
            "room_to_run_ok": ok,
            "room_pts": dist,
            "room_r": room_r,
            "nearest_level": nearest_lbl,
            "nearest_price": round(nearest_val, 2),
            "flag": None if ok else "NEAR_RESISTANCE",
        }
    else:
        below = [(lbl, val) for lbl, val in levels if val < px - min_buf]
        if not below:
            return {"room_to_run_ok": True, "room_r": None, "nearest_level": None, "flag": None}
        nearest_lbl, nearest_val = max(below, key=lambda x: x[1])
        dist = round(px - nearest_val, 2)
        room_r = round(dist / risk_1r, 2)
        ok = dist >= risk_1r
        return {
            "room_to_run_ok": ok,
            "room_pts": dist,
            "room_r": room_r,
            "nearest_level": nearest_lbl,
            "nearest_price": round(nearest_val, 2),
            "flag": None if ok else "NEAR_SUPPORT",
        }


# ---------------------------------------------------------------------------
# 5-Check Weighted Confluence & Guardrail Scorer
# ---------------------------------------------------------------------------

def evaluate_confluence(
    *,
    symbol: str,
    direction: str,                        # "BULLISH" | "BEARISH"
    spot_price: float,
    spot_stop: float,
    bars_5m: List[Dict[str, Any]],
    session_date: Optional[str] = None,
    orb_status: str = "WAITING",
    settle_ok: bool = True,
    vol_confirmed: bool = False,
    time_machine: Optional[Dict[str, Any]] = None,
    futures_data: Optional[Dict[str, Any]] = None,
    market_snapshot: Optional[Dict[str, Any]] = None,
    equity_vwap: Optional[float] = None,
    equity_vol_ratio: Optional[float] = None,
    now_dt: Optional[datetime.datetime] = None,
    spot_trigger: Optional[float] = None,
    is_expiry_day: bool = False,
    option_delta: Optional[float] = None,
    ema20_5m: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Evaluate all 5 Confluence checks and return structured scoring, veto status,
    badges, and caution warnings (0-100 scale, Hard VWAP Veto caps <= 49).
    """
    bull = direction.upper() != "BEARISH"
    is_index = symbol.upper().startswith("^")
    chop = is_midday_chop(now_dt)
    vol_threshold = 1.8 if chop else 1.5

    warnings: List[str] = []
    breakdown: Dict[str, int] = {}

    # ------------------------------------------------------------------
    # Score 1: ORB + SETTLE + Momentum (+20 max)
    # ------------------------------------------------------------------
    st_u = str(orb_status or "WAITING").upper()
    if st_u == "TRIGGERED" and settle_ok and vol_confirmed:
        pts_orb = 20
    elif st_u in ("TRIGGERED", "WEAK_VOL", "SETUP") and settle_ok:
        pts_orb = 12
    elif st_u == "INVALIDATED":
        pts_orb = 0
        warnings.append("INVALIDATED")
    elif settle_ok:
        pts_orb = 8
    else:
        pts_orb = 0
    breakdown["orb_settle"] = pts_orb

    # FIX 3: 5m EMA-20 Pullback Guard
    # If spot is below 5m EMA-20 (CE) or above (PE), penalise Score 1
    # and surface WAIT_5M_EMA_RECLAIM warning with reclaim level for UI
    _ema20_5m_val = None
    _ema20_5m_aligned = True
    if ema20_5m is not None:
        # Caller-supplied closed-bar EMA (same value the UI headline shows)
        _ema20_5m_val = round(float(ema20_5m), 2)
    elif bars_5m and len(bars_5m) >= 20:
        _closes_5m = [
            float(b["c"] if "c" in b else b["close"])
            for b in bars_5m
            if ("c" in b or "close" in b) and (b.get("c") if "c" in b else b.get("close")) is not None
        ]
        if len(_closes_5m) >= 20:
            _ema20_5m_raw = nno.compute_ema(_closes_5m, period=20)
            if _ema20_5m_raw is not None:
                _ema20_5m_val = round(_ema20_5m_raw, 2)
    if _ema20_5m_val is not None:
        _ema20_5m_aligned = (
            float(spot_price) >= _ema20_5m_val if bull
            else float(spot_price) <= _ema20_5m_val
        )
    if not _ema20_5m_aligned and _ema20_5m_val is not None:
        warnings.append("WAIT_5M_EMA_RECLAIM")
        pts_orb = max(0, pts_orb - 4)   # 20→16 or 12→8
        breakdown["orb_settle"] = pts_orb
        # Reclaim level = higher of OR trigger and EMA-20 (for CE)
        if spot_trigger is not None:
            _reclaim = (
                max(float(spot_trigger), _ema20_5m_val) if bull
                else min(float(spot_trigger), _ema20_5m_val)
            )
        else:
            _reclaim = _ema20_5m_val
        warnings.append(f"EMA20_5M_RECLAIM_AT:{round(_reclaim, 2)}")

    # ------------------------------------------------------------------
    # Check 1: Nifty Futures VWAP & Volume (+25 max, HARD VETO)
    # ------------------------------------------------------------------
    fut = futures_data or {}
    fut_ltp = fut.get("futures_ltp")
    fut_vwap = fut.get("futures_vwap")
    fut_vol_x = fut.get("futures_vol_ratio")

    # For NSE index options, check Nifty Futures vs Futures VWAP;
    # For single stocks, use stock price vs equity VWAP if present, else Futures market tone (without vetoing single stock against index futures)
    if is_index and fut_ltp and fut_vwap:
        vwap_ok = (fut_ltp >= fut_vwap) if bull else (fut_ltp <= fut_vwap)
        vwap_veto = not vwap_ok
        use_vol_x = fut_vol_x
    elif (not is_index) and equity_vwap and equity_vwap > 0:
        vwap_ok = (spot_price >= equity_vwap) if bull else (spot_price <= equity_vwap)
        vwap_veto = not vwap_ok
        use_vol_x = equity_vol_ratio
    else:
        vwap_ok = False
        vwap_veto = False
        use_vol_x = fut_vol_x if is_index else equity_vol_ratio

    pts_vwap = 0
    if vwap_veto:
        warnings.append("VWAP_VETO")
    elif vwap_ok:
        pts_vwap += 15
        if use_vol_x is not None:
            if float(use_vol_x) >= vol_threshold:
                pts_vwap += 10
            elif float(use_vol_x) >= 1.15:
                pts_vwap += 5
    breakdown["futures_vwap_vol"] = pts_vwap

    # ------------------------------------------------------------------
    # Check 2: Heavyweight Breadth & Bank Nifty Sync (+20 max, SOFT)
    # ------------------------------------------------------------------
    quotes = (market_snapshot or {}).get("quotes") or {}
    hw_aligned = 0
    hw_total = 0
    hw_details: Dict[str, float] = {}
    for sym_k, short_lbl in HEAVYWEIGHT_LABELS.items():
        q = quotes.get(sym_k)
        if q and q.get("pct_change") is not None:
            hw_total += 1
            pct_v = float(q["pct_change"])
            hw_details[short_lbl] = pct_v
            if (bull and pct_v > 0) or ((not bull) and pct_v < 0):
                hw_aligned += 1

    bn_q = quotes.get("^NSEBANK")
    bn_aligned: Optional[bool] = None
    if bn_q and bn_q.get("pct_change") is not None:
        bn_pct = float(bn_q["pct_change"])
        bn_aligned = (bn_pct > 0) if bull else (bn_pct < 0)

    pts_breadth = 0
    breadth_ok = False
    if hw_total > 0:
        if (bn_aligned is not False) and hw_aligned >= 3:
            pts_breadth = 20 if bn_aligned else 16
            breadth_ok = True
        else:
            pts_breadth = min(14, hw_aligned * 3 + (4 if bn_aligned else 0))
    breadth_str = f"{hw_aligned}/{hw_total}" if hw_total > 0 else "N/A"
    if bn_aligned is True and hw_total > 0:
        breadth_str = f"{breadth_str} + BN"
    breakdown["breadth_sync"] = pts_breadth

    # ------------------------------------------------------------------
    # Check 3: Non-Lagging 15m EMA-20 + PDH/PDL Room-to-Run (+15 max)
    # ------------------------------------------------------------------
    ema15, mtf_15m_ok = compute_mtf_15m_ema20(bars_5m, spot_price, direction=direction)
    pdh, pdl = compute_pdh_pdl_levels(bars_5m, session_date=session_date)
    room_info = check_room_to_run(spot_price, spot_stop, direction, pdh, pdl, is_index=is_index)
    room_ok = bool(room_info.get("room_to_run_ok", True))

    pts_mtf = (8 if mtf_15m_ok else 0) + (7 if room_ok else 0)
    if room_info.get("flag"):
        warnings.append(room_info["flag"])
    breakdown["mtf_room"] = pts_mtf

    # ------------------------------------------------------------------
    # Score 4: 60d Time Machine Edge (+20 max)
    # ------------------------------------------------------------------
    tm = time_machine or {}
    pts_tm = 0
    if tm.get("available") and tm.get("avg_R") is not None:
        avg_r = float(tm["avg_R"])
        if avg_r > 0.15:
            pts_tm = 20
        elif avg_r > 0.0:
            pts_tm = 14
        elif avg_r >= -0.05:
            pts_tm = 7
        else:
            pts_tm = 0
    breakdown["time_machine"] = pts_tm

    # ------------------------------------------------------------------
    # Check 4: Midday Chop Caution (Soft only, already raised vol_threshold)
    # ------------------------------------------------------------------
    if chop:
        warnings.append("MIDDAY_CHOP")

    # ------------------------------------------------------------------
    # Check 5: Weighted Confluence Score (0-100) + Hard VWAP Veto Cap <= 49
    # ------------------------------------------------------------------
    # FIX 4: 0-DTE Expiry Day Theta Penalty
    # After 11:30 IST on expiry day, ATM/OTM options (delta < 0.50)
    # get -6 penalty so safer ITM strikes rank higher automatically
    _zero_dte_penalty = 0
    if is_expiry_day and now_dt is not None and option_delta is not None:
        _now_ist = now_dt.astimezone(IST) if now_dt.tzinfo is not None else now_dt
        _cutoff = _now_ist.replace(hour=11, minute=30, second=0, microsecond=0)
        if _now_ist >= _cutoff and abs(float(option_delta)) < 0.50:
            _zero_dte_penalty = 6
            warnings.append("ZERO_DTE_THETA")

    raw_score = max(0, min(100, sum(breakdown.values()) - _zero_dte_penalty))
    final_score = min(49, raw_score) if vwap_veto else raw_score

    if vwap_veto:
        rating = "LOW CONFIDENCE / VWAP VETO"
        rating_short = "SKIP"
    elif final_score >= 80:
        rating = "A+ SETUP"
        rating_short = "A+"
    elif final_score >= 60:
        rating = "B SETUP"
        rating_short = "B"
    else:
        rating = "SKIP"
        rating_short = "SKIP"

    return {
        "score": int(final_score),
        "raw_score": int(raw_score),
        "rating": rating,
        "rating_short": rating_short,
        "direction": direction.upper(),
        "futures_symbol": (fut.get("futures_contract") or {}).get("tradingsymbol"),
        "futures_ltp": fut_ltp,
        "futures_vwap": fut_vwap,
        "futures_vol_x": fut_vol_x,
        "vol_threshold_x": vol_threshold,
        "vwap_ok": vwap_ok,
        "vwap_veto": vwap_veto,
        "breadth_aligned": breadth_str,
        "breadth_ok": breadth_ok,
        "heavyweights_aligned": hw_aligned,
        "heavyweights_total": hw_total,
        "banknifty_aligned": bn_aligned,
        "heavyweight_pct": hw_details,
        "ema20_15m": ema15,
        "mtf_15m_ok": mtf_15m_ok,
        "pdh": pdh,
        "pdl": pdl,
        "room_to_run_ok": room_ok,
        "nearest_level": room_info.get("nearest_level"),
        "nearest_level_price": room_info.get("nearest_price"),
        "room_r": room_info.get("room_r"),
        "midday_chop": chop,
        "warnings": warnings,
        "breakdown": breakdown,
    }
