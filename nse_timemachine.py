#!/home/dtp202505-u03/nse_trading/.ui_venv/bin/python3
"""
NSE 60-Day Time Machine & Monte Carlo Odds Engine
==================================================
Adapts 60-day 5m historical ORB replay + Monte Carlo session simulation
from day_skill/trader-timemachine/timemachine.py to NSE IST (09:15-15:30 IST),
with thread-safe 5-minute caching for snappy FastAPI UI performance.
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import random
import statistics
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import nse_nifty_options as nno


IST = ZoneInfo("Asia/Kolkata")
NSE_OPEN_MIN = 9 * 60 + 15     # 09:15 IST
NSE_CLOSE_MIN = 15 * 60 + 30   # 15:30 IST
SESSION_BARS = 75              # 75 x 5-min bars = 375 mins
INTERVAL_SEC = 300
DEFAULT_UI_REPLAYS = 2500
DEFAULT_CLI_REPLAYS = 10000
CACHE_TTL_SEC = 300.0          # 5-minute TTL cache

_LOCK = threading.RLock()
_CHART_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_RESULT_CACHE: Dict[Tuple[Any, ...], Tuple[float, Dict[str, Any]]] = {}


def _now_ist() -> datetime.datetime:
    return datetime.datetime.now(IST)


def _fetch_60d_cached(symbol: str, force: bool = False) -> Dict[str, Any]:
    """Fetch and parse 60d/5m Yahoo bars into full NSE sessions & return pool (cached 5m)."""
    sym = symbol.upper()
    now_ts = time.time()
    with _LOCK:
        cached = _CHART_CACHE.get(sym)
        if not force and cached and (now_ts - cached[0]) < CACHE_TTL_SEC:
            return cached[1]

    path = f"/v8/finance/chart/{urllib.parse.quote(sym)}?range=60d&interval=5m"
    raw = nno.yahoo_get_json(path, timeout=12)
    sessions = parse_nse_sessions_from_chart(raw)
    if not sessions:
        raise ValueError(f"Insufficient 60d/5m history for {sym}")
    pool = build_pool(sessions)
    bundle = {
        "symbol": sym,
        "sessions": sessions,
        "pool": pool,
    }
    with _LOCK:
        _CHART_CACHE[sym] = (now_ts, bundle)
    return bundle


def parse_nse_sessions_from_chart(
    data: Dict[str, Any],
    today_date: Optional[datetime.date] = None,
) -> List[Tuple[str, List[Dict[str, float]]]]:
    """
    Parse Yahoo 60d 5-min chart JSON into ordered list of `(YYYY-MM-DD, 75-bar list)`
    for completed regular NSE sessions (09:15 to 15:30 IST) strictly prior to today.
    """
    res = ((data.get("chart") or {}).get("result") or [None])[0]
    if not res:
        return []
    stamps = res.get("timestamp") or []
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    opens = q.get("open") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []
    vols = q.get("volume") or []

    cutoff_iso = (today_date or _now_ist().date()).isoformat()
    by_day: Dict[str, Dict[int, Dict[str, float]]] = {}

    for i, ts in enumerate(stamps):
        if ts is None:
            continue
        ts_int = int(ts)
        if ts_int % INTERVAL_SEC != 0:
            continue
        o = opens[i] if i < len(opens) else None
        h = highs[i] if i < len(highs) else None
        l = lows[i] if i < len(lows) else None
        c = closes[i] if i < len(closes) else None
        if None in (o, h, l, c) or c <= 0 or o <= 0 or h <= 0 or l <= 0:
            continue

        dt_ist = datetime.datetime.fromtimestamp(ts_int, tz=datetime.timezone.utc).astimezone(IST)
        day_iso = dt_ist.date().isoformat()
        if day_iso >= cutoff_iso:
            continue
        mins = dt_ist.hour * 60 + dt_ist.minute - NSE_OPEN_MIN
        if mins < 0 or mins >= SESSION_BARS * 5:
            continue
        slot = mins // 5
        v = vols[i] if i < len(vols) and vols[i] is not None else 0
        by_day.setdefault(day_iso, {})[slot] = {
            "o": float(o),
            "h": float(h),
            "l": float(l),
            "c": float(c),
            "v": int(v),
        }

    sessions: List[Tuple[str, List[Dict[str, float]]]] = []
    for day_iso in sorted(by_day):
        slot_map = by_day[day_iso]
        # Accept sessions with >= 60 bars (overcomes occasional 1-2 dropped Yahoo candles)
        if len(slot_map) < 60 or 0 not in slot_map:
            continue
        filled: List[Dict[str, float]] = []
        last_bar = slot_map[0]
        for s in range(SESSION_BARS):
            if s in slot_map:
                last_bar = slot_map[s]
                filled.append(last_bar)
            else:
                pc = last_bar["c"]
                filled.append({"o": pc, "h": pc, "l": pc, "c": pc, "v": 0})
        sessions.append((day_iso, filled))
    return sessions


def build_pool(sessions: List[Tuple[str, List[Dict[str, float]]]]) -> List[List[Tuple[float, float, float, float]]]:
    """pool[i] = list of past session bars i expressed as multiples of bar i-1 close."""
    pool: List[List[Tuple[float, float, float, float]]] = [[] for _ in range(SESSION_BARS)]
    for _, bars in sessions:
        for i in range(1, SESSION_BARS):
            pc = bars[i - 1]["c"]
            if pc <= 0:
                continue
            b = bars[i]
            pool[i].append((b["o"] / pc, b["h"] / pc, b["l"] / pc, b["c"] / pc))
    return pool


def simulate(
    pool: List[List[Tuple[float, float, float, float]]],
    entry: float,
    stop: float,
    target: float,
    k: int = 3,
    last: int = 70,
    replays: int = DEFAULT_UI_REPLAYS,
    seed: int = 19,
    window: int = 2,
    side: str = "buy",
) -> Dict[str, Any]:
    """Monte Carlo replay of bars k+1..last with conservative intra-bar stop-first check."""
    is_long = side != "sell"
    risk = (entry - stop) if is_long else (stop - entry)
    if risk <= 0:
        raise ValueError("Invalid entry/stop direction for simulation")
    r_target = round(((target - entry) if is_long else (entry - target)) / risk, 4)

    rng = random.Random(seed)
    choice = rng.choice
    outcomes: List[str] = []
    closes: List[float] = []

    k_clamped = max(1, min(k, SESSION_BARS - 3))
    last_clamped = max(k_clamped + 1, min(last, SESSION_BARS - 1))

    for _ in range(replays):
        p = float(entry)
        outcome: Optional[str] = None
        for i in range(k_clamped + 1, last_clamped + 1):
            lo_idx = max(1, i - window)
            hi_idx = min(SESSION_BARS - 1, i + window)
            slot_pick = rng.randint(lo_idx, hi_idx) if window > 0 else i
            bucket = pool[slot_pick] or pool[i]
            if not bucket:
                continue
            _, h_m, l_m, c_m = choice(bucket)
            hi = p * h_m
            lo = p * l_m
            cl = p * c_m
            if outcome is None:
                if is_long:
                    if lo <= stop:
                        outcome = "stop"
                    elif hi >= target:
                        outcome = "target"
                else:
                    if hi >= stop:
                        outcome = "stop"
                    elif lo <= target:
                        outcome = "target"
            p = cl
        outcomes.append(outcome or "close")
        closes.append(p)

    cnt_t = outcomes.count("target")
    cnt_s = outcomes.count("stop")
    cnt_c = outcomes.count("close")
    green = sum(
        1 for o, cl in zip(outcomes, closes)
        if o == "target" or (o == "close" and (cl > entry if is_long else cl < entry))
    )
    r_vals = [
        r_target if o == "target"
        else (-1.0 if o == "stop" else (((cl - entry) if is_long else (entry - cl)) / risk))
        for o, cl in zip(outcomes, closes)
    ]

    p_target = cnt_t / float(replays)
    p_stop = cnt_s / float(replays)
    p_neither = cnt_c / float(replays)
    p_green = green / float(replays)
    avg_r = statistics.mean(r_vals) if r_vals else 0.0

    # Verdict classification matching day_skill lean math
    decisive = p_target + p_stop
    if decisive > 0:
        win_share = p_target / decisive
        break_even = 1.0 / (1.0 + max(0.1, r_target))
        edge = win_share - break_even
    else:
        edge = 0.0

    if edge >= 0.04 and avg_r >= 0.03:
        verdict = "STRONG_EDGE"
        verdict_label = "STRONG EDGE"
    elif edge <= -0.04 or avg_r <= -0.08:
        verdict = "LOW_ODDS"
        verdict_label = "LOW ODDS"
    else:
        verdict = "NEUTRAL"
        verdict_label = "NEUTRAL"

    return {
        "replays": replays,
        "p_target": round(p_target * 100.0, 1),
        "p_stop": round(p_stop * 100.0, 1),
        "p_neither": round(p_neither * 100.0, 1),
        "p_green": round(p_green * 100.0, 1),
        "avg_R": round(avg_r, 2),
        "r_target": round(r_target, 2),
        "edge_pct": round(edge * 100.0, 1),
        "verdict": verdict,
        "verdict_label": verdict_label,
    }


def history_replay(
    sessions: List[Tuple[str, List[Dict[str, float]]]],
    or_bars_n: int = 3,
    target_r: float = 2.0,
    stop_mode: str = "or_mid",
    last: int = 70,
    side: str = "buy",
) -> Dict[str, Any]:
    """Replay ORB rule across every past complete NSE session in 60d window."""
    is_long = side != "sell"
    trades: List[Dict[str, Any]] = []
    last_clamped = min(last, SESSION_BARS - 1)

    for day_iso, bars in sessions:
        rng = bars[:or_bars_n]
        oh = max(b["h"] for b in rng)
        ol = min(b["l"] for b in rng)
        kk = next(
            (i for i in range(or_bars_n, last_clamped + 1)
             if (bars[i]["c"] > oh if is_long else bars[i]["c"] < ol)),
            None,
        )
        if kk is None:
            continue
        e = round(bars[kk]["c"], 2)
        if stop_mode == "or_low":
            s = ol if is_long else oh
        else:
            s = round((oh + ol) / 2.0, 2)
        risk = (e - s) if is_long else (s - e)
        if risk <= 0:
            continue
        t = (e + target_r * risk) if is_long else (e - target_r * risk)

        outcome: Optional[str] = None
        for b in bars[kk + 1 : last_clamped + 1]:
            if (b["l"] <= s) if is_long else (b["h"] >= s):
                outcome = "stop"
                break
            if (b["h"] >= t) if is_long else (b["l"] <= t):
                outcome = "target"
                break
        cl = bars[last_clamped]["c"]
        r_val = (
            target_r if outcome == "target"
            else (-1.0 if outcome == "stop" else (((cl - e) if is_long else (e - cl)) / risk))
        )
        trades.append({"date": day_iso, "outcome": outcome or "close", "R": round(r_val, 2)})

    trg = len(trades)
    t_cnt = sum(1 for x in trades if x["outcome"] == "target")
    s_cnt = sum(1 for x in trades if x["outcome"] == "stop")
    g_cnt = sum(1 for x in trades if x["R"] > 0)
    return {
        "sessions": len(sessions),
        "triggered": trg,
        "target": t_cnt,
        "stop": s_cnt,
        "win_rate": round((100.0 * g_cnt / trg), 1) if trg else 0.0,
        "avg_R": round(statistics.mean(x["R"] for x in trades), 2) if trades else 0.0,
    }


def _current_slot_k(now_dt: Optional[datetime.datetime] = None) -> int:
    now = now_dt or _now_ist()
    mins = now.hour * 60 + now.minute - NSE_OPEN_MIN
    if mins < 15 or mins >= (SESSION_BARS - 3) * 5:
        return 3  # Classic 09:30 IST post-OR slot for pre-market / after-hours odds
    return max(3, min(SESSION_BARS - 6, mins // 5))


def evaluate_trade_odds(
    symbol: str,
    entry: float,
    stop: float,
    target: float,
    side: str = "buy",
    stop_mode: str = "or_mid",
    replays: int = DEFAULT_UI_REPLAYS,
    basis_label: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """
    Compute 60d historical ORB replay + Monte Carlo odds with 5-minute result cache.
    Never throws on upstream Yahoo outage — returns clean fallback status dict.
    """
    sym = symbol.upper()
    e_r = round(float(entry), 2)
    s_r = round(float(stop), 2)
    t_r = round(float(target), 2)
    side_n = "sell" if side.lower() == "sell" else "buy"
    cache_key = (sym, e_r, s_r, t_r, side_n, stop_mode, int(replays))

    now_ts = time.time()
    with _LOCK:
        cached = _RESULT_CACHE.get(cache_key)
        if not force and cached and (now_ts - cached[0]) < CACHE_TTL_SEC:
            return cached[1]

    try:
        bundle = _fetch_60d_cached(sym, force=force)
        sessions = bundle["sessions"]
        pool = bundle["pool"]
        k_slot = _current_slot_k()
        mc = simulate(pool, e_r, s_r, t_r, k=k_slot, last=70, replays=replays, side=side_n)
        hist = history_replay(sessions, or_bars_n=3, target_r=mc["r_target"], stop_mode=stop_mode, last=70, side=side_n)
        result = {
            **mc,
            "history": hist,
            "basis": basis_label or ("Underlying Spot (^NSEI)" if sym == "^NSEI" else "Direct Stock (5m)"),
            "available": True,
            "error": None,
        }
        with _LOCK:
            _RESULT_CACHE[cache_key] = (now_ts, result)
        return result
    except Exception as exc:
        return {
            "available": False,
            "replays": 0,
            "p_target": None,
            "p_stop": None,
            "p_neither": None,
            "p_green": None,
            "avg_R": None,
            "r_target": None,
            "edge_pct": None,
            "verdict": "NEUTRAL",
            "verdict_label": "UNAVAILABLE",
            "history": None,
            "basis": basis_label or sym,
            "error": str(exc),
        }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="NSE 60-Day Time Machine & Monte Carlo Engine")
    parser.add_argument("--symbol", required=True, help="NSE ticker (e.g. ^NSEI or RELIANCE.NS)")
    parser.add_argument("--entry", type=float, required=True, help="Entry trigger price")
    parser.add_argument("--stop", type=float, required=True, help="Stop loss price")
    parser.add_argument("--target", type=float, required=True, help="Target price")
    parser.add_argument("--side", choices=["buy", "sell"], default="buy")
    parser.add_argument("--replays", type=int, default=DEFAULT_CLI_REPLAYS)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    res = evaluate_trade_odds(
        args.symbol,
        args.entry,
        args.stop,
        args.target,
        side=args.side,
        replays=max(100, min(50000, args.replays)),
        force=True,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(
            f"{args.symbol} ({res['basis']} | {res['replays']} replays) -> "
            f"Win: {res['p_target']}% | Stop: {res['p_stop']}% | "
            f"Avg R: {res['avg_R']:+.2f} | Verdict: {res['verdict_label']}"
        )
        if res.get("history"):
            h = res["history"]
            print(
                f"60d History: {h['triggered']}/{h['sessions']} triggered | "
                f"Target {h['target']} / Stop {h['stop']} | Green {h['win_rate']}% | Avg R {h['avg_R']:+.2f}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
