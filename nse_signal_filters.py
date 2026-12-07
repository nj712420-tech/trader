#!/home/dtp202505-u03/nse_trading/.ui_venv/bin/python3
"""
NSE Signal Quality Filters, Multi-Pattern Setups & Spread-Survival Stop Guards
===============================================================================
Ported & adapted for NSE IST from /home/dtp202505-u03/Desktop/day_skill:
  1. Bar-close SETTLE guard (reject incomplete / lagging 5m candles).
  2. Volume breakout confirmation for equities (min_volume_x default 1.4x)
     and Candle Body/Range + EMA-20 + Futures volume momentum for ^NSEI index options.
  3. Flexible Stop Loss engine (or_mid, or_low, atr14, pct) with MIN_RISK_PCT (0.05%)
     spread-survival guard.
  4. Multi-pattern daily stock setup detector (breakout_20d, bull_flag,
     reclaim_ma20, oversold, oversold_bounce).
"""

from __future__ import annotations

import datetime
import math
from typing import Any, Dict, List, Optional, Tuple


SETTLE_SEC = 60
MIN_RISK_PCT = 0.05          # 0.05% minimum underlying risk to survive bid-ask spread
DEFAULT_MIN_VOLUME_X = 1.4   # Equities: breakout bar vol >= 1.4x OR avg volume
DEFAULT_MIN_BODY_RATIO = 0.55
ATR_BARS = 14


def nse_equity_tick(price: float) -> float:
    return 0.01 if float(price) < 250.0 else 0.05


def round_tick(price: float, tick: float = 0.05, direction: str = "nearest") -> float:
    if tick <= 0:
        return round(float(price), 2)
    steps = float(price) / tick
    if direction == "down":
        val = math.floor(steps + 1e-9) * tick
    elif direction == "up":
        val = math.ceil(steps - 1e-9) * tick
    else:
        val = round(steps) * tick
    return round(val, 2)


# ---------------------------------------------------------------------------
# 1. Bar-Close SETTLE Guard
# ---------------------------------------------------------------------------

def filter_closed_bars(
    bars: List[Dict[str, Any]],
    now_dt: Optional[datetime.datetime] = None,
    interval_sec: int = 300,
    data_time_ts: Optional[int] = None,
    settle_sec: int = SETTLE_SEC,
) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]], Dict[str, Any]]:
    """
    Strictly filter on-grid closed candles.
    Drops off-grid live ticks and in-progress candles where end_ts > now_ts,
    or where Yahoo/feed regularMarketTime hasn't reached bar close + settle buffer.
    """
    if not bars:
        return [], None, {"settle_ok": False, "dropped_incomplete": 0, "data_lag_note": "No bars"}

    now_ts = int(now_dt.timestamp()) if now_dt is not None else int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    on_grid: List[Dict[str, Any]] = [b for b in bars if int(b["t"]) % interval_sec == 0]
    if not on_grid:
        return [], None, {"settle_ok": False, "dropped_incomplete": len(bars), "data_lag_note": "No on-grid bars"}

    max_t = max(int(b["t"]) for b in on_grid)
    closed: List[Dict[str, Any]] = []
    forming: Optional[Dict[str, Any]] = None
    dropped = 0

    for b in on_grid:
        t_start = int(b["t"])
        end_ts = t_start + interval_sec
        if end_ts <= now_ts:
            # Feed caught up if data_time >= end_ts, a newer bar exists, or settle buffer elapsed
            settled = (
                data_time_ts is None
                or int(data_time_ts) >= end_ts
                or t_start < max_t
                or now_ts >= end_ts + settle_sec
            )
            if settled:
                closed.append(b)
            else:
                forming = b
                dropped += 1
        elif t_start <= now_ts:
            forming = b
            dropped += 1

    lag_note = None
    if forming and end_ts_of(forming, interval_sec) <= now_ts:
        lag_note = f"Latest candle settling (< {settle_sec}s feed lag)"

    return closed, forming, {
        "settle_ok": len(closed) > 0,
        "dropped_incomplete": dropped,
        "data_lag_note": lag_note,
    }


def end_ts_of(bar: Dict[str, Any], interval_sec: int = 300) -> int:
    return int(bar["t"]) + interval_sec


# ---------------------------------------------------------------------------
# 2. Volume & Momentum Confirmation
# ---------------------------------------------------------------------------

def evaluate_equity_volume(
    trig_bar: Optional[Dict[str, Any]],
    or_bars: List[Dict[str, Any]],
    min_volume_x: float = DEFAULT_MIN_VOLUME_X,
) -> Dict[str, Any]:
    """Check whether breakout bar volume meets >= min_volume_x of OR average volume."""
    or_vols = [int(b.get("v") or 0) for b in or_bars if int(b.get("v") or 0) > 0]
    avg_or_vol = (sum(or_vols) / float(len(or_vols))) if or_vols else None

    if trig_bar is None:
        return {
            "vol_confirmed": False,
            "vol_flag": "WAIT",
            "vol_ratio": None,
            "avg_or_vol": int(round(avg_or_vol)) if avg_or_vol else None,
            "bar_vol": None,
            "vol_label": "Awaiting Breakout",
        }

    bar_vol = int(trig_bar.get("v") or 0)
    if not avg_or_vol or avg_or_vol <= 0 or bar_vol <= 0:
        return {
            "vol_confirmed": False,
            "vol_flag": "WEAK_VOL",
            "vol_ratio": None,
            "avg_or_vol": int(round(avg_or_vol)) if avg_or_vol else None,
            "bar_vol": bar_vol,
            "vol_label": "Weak Vol (N/A)",
        }

    ratio = round(bar_vol / avg_or_vol, 2)
    confirmed = ratio >= float(min_volume_x)
    return {
        "vol_confirmed": confirmed,
        "vol_flag": "VOL_OK" if confirmed else "WEAK_VOL",
        "vol_ratio": ratio,
        "avg_or_vol": int(round(avg_or_vol)),
        "bar_vol": bar_vol,
        "vol_label": f"Vol OK ({ratio:.2f}x)" if confirmed else f"Weak Vol ({ratio:.2f}x < {min_volume_x:.1f}x)",
    }


def evaluate_index_momentum(
    bar: Optional[Dict[str, Any]],
    spot: float,
    option_type: Optional[str],
    ema20: Optional[float] = None,
    futures_vol_ratio: Optional[float] = None,
    min_body_ratio: float = DEFAULT_MIN_BODY_RATIO,
) -> Dict[str, Any]:
    """
    Confirmation for ^NSEI index options where spot index volume is 0:
      - Candle body-to-range ratio >= min_body_ratio (0.55)
      - Direction matches CE/PE breakout
      - Spot aligned with EMA-20 (above for CE, below for PE)
      - Or Nifty Futures volume ratio >= 1.3x if supplied
    """
    if bar is None or not option_type:
        return {
            "vol_confirmed": False,
            "vol_flag": "WAIT",
            "body_ratio": 0.0,
            "ema_aligned": True,
            "futures_vol_ratio": futures_vol_ratio,
            "vol_label": "Awaiting Breakout",
        }

    o = float(bar.get("o") if bar.get("o") is not None else bar["c"])
    h = float(bar["h"])
    l = float(bar["l"])
    c = float(bar["c"])
    bar_range = max(0.0, h - l)
    body = abs(c - o)
    body_ratio = round(body / bar_range, 2) if bar_range > 1e-6 else 0.0

    opt = option_type.upper()
    dir_ok = (c >= o) if opt == "CE" else (c <= o)
    ema_aligned = True
    if ema20 is not None:
        ema_aligned = (spot >= float(ema20)) if opt == "CE" else (spot <= float(ema20))

    fut_ok = futures_vol_ratio is not None and float(futures_vol_ratio) >= 1.3
    body_ok = dir_ok and body_ratio >= float(min_body_ratio)
    confirmed = ema_aligned and (body_ok or fut_ok)

    reasons: List[str] = []
    reasons.append(f"Body {int(round(body_ratio * 100))}%")
    if ema20 is not None:
        reasons.append("EMA20 OK" if ema_aligned else "vs EMA20")
    if futures_vol_ratio is not None:
        reasons.append(f"FutVol {float(futures_vol_ratio):.1f}x")

    return {
        "vol_confirmed": confirmed,
        "vol_flag": "MOMENTUM_OK" if confirmed else "WEAK_VOL",
        "body_ratio": body_ratio,
        "ema_aligned": ema_aligned,
        "futures_vol_ratio": futures_vol_ratio,
        "vol_label": f"{'Momentum OK' if confirmed else 'Weak Momentum'} ({', '.join(reasons)})",
    }


# ---------------------------------------------------------------------------
# 3. ATR(14), Flexible Stop Loss & Spread-Survival Guard (MIN_RISK_PCT = 0.05%)
# ---------------------------------------------------------------------------

def compute_atr(bars: List[Dict[str, Any]], period: int = ATR_BARS) -> Tuple[Optional[float], int]:
    """Compute Average True Range over the last `period` closed bars."""
    if not bars:
        return None, 0
    trs: List[float] = []
    prev_close: Optional[float] = None
    for b in bars:
        h = float(b["h"])
        l = float(b["l"])
        c = float(b["c"])
        tr = max(0.0, h - l)
        if prev_close is not None:
            tr = max(tr, abs(h - prev_close), abs(l - prev_close))
        trs.append(tr)
        prev_close = c
    if not trs:
        return None, 0
    window = trs[-period:]
    return round(sum(window) / float(len(window)), 4), len(window)


def enforce_min_risk_pct(
    entry: float,
    stop: float,
    tick: float = 0.05,
    min_risk_pct: float = MIN_RISK_PCT,
    side: str = "LONG",
    reject_too_tight: bool = False,
) -> Dict[str, Any]:
    """
    Ensure stop distance is >= min_risk_pct (default 0.05% of entry) so spread/noise
    does not trivially wick out the position. Widens cleanly unless reject_too_tight=True.
    """
    e = float(entry)
    s = float(stop)
    if e <= 0:
        raise ValueError("Entry price must be positive")
    min_dist = e * (float(min_risk_pct) / 100.0)
    is_long = side.upper() != "SHORT"
    raw_dist = (e - s) if is_long else (s - e)
    raw_risk_pct = round((raw_dist / e) * 100.0, 4)

    if raw_dist >= min_dist and raw_dist > 0:
        final_s = round_tick(s, tick, "down" if is_long else "up")
        final_dist = (e - final_s) if is_long else (final_s - e)
        if final_dist >= min_dist:
            return {
                "stop": final_s,
                "risk_pct": round((final_dist / e) * 100.0, 4),
                "adjusted": False,
                "guard_ok": True,
                "note": "Spread guard OK",
            }

    if reject_too_tight:
        raise ValueError(
            f"Stop distance {raw_risk_pct:.3f}% is tighter than {min_risk_pct:.2f}% spread-survival floor."
        )

    # Widen cleanly to spread-safe floor
    safe_raw = (e - min_dist) if is_long else (e + min_dist)
    safe_s = round_tick(max(tick, safe_raw), tick, "down" if is_long else "up")
    if is_long and safe_s >= e:
        safe_s = round_tick(max(tick, e - tick), tick, "down")
    elif (not is_long) and safe_s <= e:
        safe_s = round_tick(e + tick, tick, "up")
    final_dist = abs(e - safe_s)
    return {
        "stop": safe_s,
        "risk_pct": round((final_dist / e) * 100.0, 4),
        "adjusted": True,
        "guard_ok": True,
        "note": f"Widened to {min_risk_pct:.2f}% spread floor",
    }


def compute_stop_alternatives(
    entry: float,
    or_high: Optional[float],
    or_low: Optional[float],
    bars: Optional[List[Dict[str, Any]]] = None,
    tick: Optional[float] = None,
    side: str = "LONG",
    atr_mult: float = 1.5,
    pct_stop: float = 0.5,
    min_risk_pct: float = MIN_RISK_PCT,
) -> Dict[str, Any]:
    """
    Pre-calculate stop alternatives (`or_mid`, `or_low`, `atr14`, `pct`) for a setup,
    each checked against the MIN_RISK_PCT spread-survival guard.
    """
    e = float(entry)
    t = tick if tick is not None else nse_equity_tick(e)
    is_long = side.upper() != "SHORT"

    or_mid_raw = ((float(or_high) + float(or_low)) / 2.0) if (or_high is not None and or_low is not None) else (
        e * (1.0 - pct_stop / 100.0) if is_long else e * (1.0 + pct_stop / 100.0)
    )
    or_low_raw = float(or_low) if (is_long and or_low is not None) else (
        float(or_high) if ((not is_long) and or_high is not None) else or_mid_raw
    )

    atr_val, atr_bars = compute_atr(bars or [], period=ATR_BARS)
    if atr_val and atr_val > 0:
        atr_raw = (e - atr_mult * atr_val) if is_long else (e + atr_mult * atr_val)
    else:
        atr_raw = or_mid_raw

    pct_raw = (e * (1.0 - pct_stop / 100.0)) if is_long else (e * (1.0 + pct_stop / 100.0))

    # Ensure long stops sit below entry (or above for short reference) after guard
    alts: Dict[str, Any] = {}
    guards: Dict[str, Any] = {}
    for key, raw_val in (("or_mid", or_mid_raw), ("or_low", or_low_raw), ("atr14", atr_raw), ("pct", pct_raw)):
        valid_side = (raw_val < e) if is_long else (raw_val > e)
        if not valid_side:
            raw_val = pct_raw
        g = enforce_min_risk_pct(e, raw_val, tick=t, min_risk_pct=min_risk_pct, side=side)
        alts[key] = g["stop"]
        guards[key] = g

    return {
        "atr14": round(atr_val, 2) if atr_val is not None else None,
        "atr_bars": atr_bars,
        "stop_alternatives": alts,
        "guards": guards,
        "min_risk_pct": min_risk_pct,
    }


# ---------------------------------------------------------------------------
# 4. Multi-Pattern Daily Stock Setup Detector (ported from day_skill scan.py)
# ---------------------------------------------------------------------------

def wilder_rsi(closes: List[float], period: int = 14) -> Optional[float]:
    if len(closes) < period + 1:
        return None
    gains = [max(0.0, closes[i] - closes[i - 1]) for i in range(1, len(closes))]
    losses = [max(0.0, closes[i - 1] - closes[i]) for i in range(1, len(closes))]
    avg_g = sum(gains[:period]) / period
    avg_l = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_g = (avg_g * (period - 1) + gains[i]) / period
        avg_l = (avg_l * (period - 1) + losses[i]) / period
    return 100.0 - 100.0 / (1.0 + avg_g / avg_l) if avg_l else 100.0


def find_daily_setups(closes: List[float]) -> Tuple[List[str], Dict[str, Any]]:
    """Detect 20d high breakout, bull flag, MA20 reclaim, oversold, and oversold bounce."""
    if len(closes) < 25:
        return [], {}
    last = float(closes[-1])
    hi20 = max(closes[-21:-1])
    lo5 = min(closes[-5:])
    hi5 = max(closes[-5:])
    ma20 = sum(closes[-20:]) / 20.0
    ma20_prev = sum(closes[-21:-1]) / 20.0
    run_pct = (closes[-6] / closes[-16] - 1.0) if closes[-16] > 0 else 0.0
    rng5 = ((hi5 - lo5) / last) if last > 0 else 1.0
    r = wilder_rsi(closes)
    r_prev = wilder_rsi(closes[:-1])

    tags: List[str] = []
    if last > hi20:
        tags.append("breakout_20d")
    if run_pct > 0.10 and rng5 < 0.05:
        tags.append("bull_flag")
    if closes[-2] < ma20_prev and last > ma20:
        tags.append("reclaim_ma20")
    if r is not None and r < 30.0:
        tags.append("oversold")
    if r_prev is not None and r_prev < 30.0 and last > closes[-2]:
        tags.append("oversold_bounce")

    return tags, {
        "rsi": round(r, 1) if r is not None else None,
        "rsi_prev": round(r_prev, 1) if r_prev is not None else None,
        "high20": round(hi20, 2),
        "ma20": round(ma20, 2),
        "low5": round(lo5, 2),
        "run_pct": round(run_pct * 100.0, 1),
        "range5_pct": round(rng5 * 100.0, 1),
    }
