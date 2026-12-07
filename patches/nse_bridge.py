#!/usr/bin/env python3
"""
Non-invasive NSE runtime adapter for /home/dtp202505-u03/Desktop/day_skill.
Preserves .NS / .BO Yahoo suffixes and maps session/clock rules to NSE IST (09:15-15:30)
without modifying any files in the US repository.
"""
import datetime
import importlib.util
import os
import sys
import urllib.parse

SKILL_DIR = "/home/dtp202505-u03/Desktop/day_skill"

NSE_HOLIDAYS = {
    "2026-01-26": "Republic Day",
    "2026-03-25": "Holi",
    "2026-04-02": "Ram Navami",
    "2026-04-10": "Good Friday",
    "2026-04-14": "Dr. Ambedkar Jayanti",
    "2026-05-01": "Maharashtra Day",
    "2026-08-15": "Independence Day",
    "2026-10-02": "Gandhi Jayanti",
    "2026-10-22": "Diwali (Laxmi Pujan)",
    "2026-11-05": "Diwali Balipratipada",
    "2026-12-25": "Christmas",
}

def _load(rel_path, mod_name):
    full = os.path.join(SKILL_DIR, rel_path)
    spec = importlib.util.spec_from_file_location(mod_name, full)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

def _preserve_nse_suffix(sym):
    s = sym.upper()
    if s.endswith((".NS", ".BO")):
        return s
    return s.replace(".", "-")

def _patch_ist_calendar(mod, open_time, close_time):
    mod.eastern_offset = lambda utc: 5.5
    mod.to_eastern = lambda utc: utc.replace(tzinfo=None) + datetime.timedelta(hours=5.5)
    mod.eastern_to_utc = lambda local: local - datetime.timedelta(hours=5.5)
    if hasattr(mod, "NYSE_HOLIDAYS"):
        mod.NYSE_HOLIDAYS = dict(NSE_HOLIDAYS)
    if hasattr(mod, "NYSE_EARLY_CLOSE"):
        mod.NYSE_EARLY_CLOSE = {}
    if hasattr(mod, "OPEN"):
        mod.OPEN = open_time
    if hasattr(mod, "CLOSE"):
        mod.CLOSE = close_time
    if hasattr(mod, "OPEN_MIN"):
        mod.OPEN_MIN = 9 * 60 + 15
    if hasattr(mod, "CLOSE_MIN"):
        mod.CLOSE_MIN = 15 * 60 + 30
    if hasattr(mod, "SESSION_BARS"):
        mod.SESSION_BARS = 75

def run_scan(argv):
    mod = _load("trader-scanner/scan.py", "scan_nse")
    mod.to_yahoo = _preserve_nse_suffix
    mod.money = lambda x: "₹{:,.2f}".format(x)
    _patch_ist_calendar(mod, datetime.time(9, 15), datetime.time(15, 30))
    orig_describe = getattr(mod, "describe_daily", None)
    return mod.main(argv)

def run_entry(argv):
    mod = _load("trader-entry/entry.py", "entry_nse")
    mod.yahoo_symbol = _preserve_nse_suffix
    mod.DEFAULTS = {"no_entries_before": "09:30", "no_entries_after": "15:00"}
    _patch_ist_calendar(mod, datetime.time(9, 15), datetime.time(15, 30))
    orig_describe = mod.describe
    def describe_ist(res):
        lines = orig_describe(res)
        return [ln.replace(" ET ", " IST ").replace("NYSE", "NSE").replace("$", "₹") for ln in lines]
    mod.describe = describe_ist
    return mod.main(argv)

def run_timemachine(argv):
    mod = _load("trader-timemachine/timemachine.py", "tm_nse")
    mod.chart_url = lambda sym, host="query2": "https://%s.finance.yahoo.com/v8/finance/chart/%s?range=60d&interval=5m" % (
        host, urllib.parse.quote(_preserve_nse_suffix(sym)))
    _patch_ist_calendar(mod, datetime.time(9, 15), datetime.time(15, 30))
    orig_tm = mod.time_machine
    def tm_nse(text, plan, now_utc, replays=10000, seed=19, window=2, until=None, source="yahoo"):
        # Wrap plan symbol normalization when meta.symbol preserves .NS/.BO
        sym = plan.get("symbol", "")
        if sym.upper().endswith((".NS", ".BO")):
            orig_replace = str
        return orig_tm(text, plan, now_utc, replays=replays, seed=seed, window=window, until=until, source=source)
    # Note: timemachine checks meta["symbol"] != sym.replace(".", "-") — patch chart_result to normalize meta["symbol"]
    orig_chart_result = mod.chart_result
    def chart_result_nse(text, sym):
        r = orig_chart_result(text, sym)
        meta = r.get("meta")
        if isinstance(meta, dict) and str(meta.get("symbol") or "").upper().endswith((".NS", ".BO")):
            meta = dict(meta)
            meta["symbol"] = str(meta["symbol"]).upper().replace(".", "-")
            r = dict(r, meta=meta)
        return r
    mod.chart_result = chart_result_nse
    return mod.main(argv)

def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("scan", "entry", "timemachine"):
        print("Usage: nse_bridge.py {scan|entry|timemachine} [args...]", file=sys.stderr)
        return 2
    tool, rest = sys.argv[1], sys.argv[2:]
    return {"scan": run_scan, "entry": run_entry, "timemachine": run_timemachine}[tool](rest)

if __name__ == "__main__":
    sys.exit(main())
