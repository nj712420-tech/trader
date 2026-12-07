#!/bin/bash
# ============================================================
# NSE INDIA — FULL MARKET ANALYSIS
# Usage: bash ~/nse_trading/run_all_nse.sh
# ============================================================

export SEC_USER_AGENT="NJ User nj712420@gmail.com"
SKILL="/home/dtp202505-u03/Desktop/day_skill"
WORK="/home/dtp202505-u03/nse_trading"
BRIDGE="$WORK/patches/nse_bridge.py"
LOG="$WORK/logs/run_$(date +%Y%m%d_%H%M).log"

mkdir -p "$WORK/trader" "$WORK/logs" "$WORK/reports"
exec > >(tee -a "$LOG") 2>&1

echo "=================================================="
echo "  NSE INDIA ANALYSIS — $(date '+%d %b %Y %H:%M IST')"
echo "=================================================="

echo ""
echo "[1/7] Market Clock..."
python3 "$WORK/nse_clock.py"

echo ""
echo "[2/7] Building Nifty 500 Universe..."
python3 "$WORK/nse_universe.py" --index nifty500 || \
    echo "Auto-fetch failed — using existing universe.txt"

echo ""
echo "[3/7] Market News..."
python3 "$WORK/nse_news.py" RELIANCE TCS INFY HDFCBANK ICICIBANK \
    > "$WORK/reports/news_$(date +%Y%m%d).txt" 2>&1
head -30 "$WORK/reports/news_$(date +%Y%m%d).txt"

echo ""
echo "[4/7] Daily Scanner (day_skill scan.py via NSE bridge with .NS tickers)..."
cd "$WORK" || exit 1
python3 "$BRIDGE" scan daily --min-price 20 --min-volume 500000 \
    > "$WORK/reports/scanner_$(date +%Y%m%d).txt" 2>&1
head -25 "$WORK/reports/scanner_$(date +%Y%m%d).txt"

echo ""
echo "[5/7] Top NSE Stocks Analysis..."
: > "$WORK/reports/entry_signals_$(date +%Y%m%d).txt"
for STOCK in RELIANCE.NS TCS.NS INFY.NS HDFCBANK.NS ICICIBANK.NS SBIN.NS TATAMOTORS.NS WIPRO.NS; do
    echo "  Checking $STOCK..."
    python3 "$BRIDGE" entry check "$STOCK" \
        >> "$WORK/reports/entry_signals_$(date +%Y%m%d).txt" 2>&1
    sleep 2
done
head -40 "$WORK/reports/entry_signals_$(date +%Y%m%d).txt"

echo ""
echo "[6/7] Position Size Example (RELIANCE)..."
python3 "$WORK/nse_sizer.py" --entry 1434.25 --stop 1421.40

echo ""
echo "[7/7] Time Machine..."
cd "$WORK" || exit 1
python3 "$BRIDGE" timemachine run \
    > "$WORK/reports/timemachine_$(date +%Y%m%d).txt" 2>&1
head -15 "$WORK/reports/timemachine_$(date +%Y%m%d).txt"

echo ""
echo "=================================================="
echo "  ANALYSIS DONE — $(date '+%H:%M IST')"
echo "  Reports: $WORK/reports/"
echo "  Log: $LOG"
echo "=================================================="
