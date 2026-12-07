#!/bin/bash
# Start NSE Paper Trading Terminal (FastAPI on :8055 + Vite UI on :5173)
set -e

WORK="/home/dtp202505-u03/nse_trading"
VENV_UVICORN="$WORK/.ui_venv/bin/uvicorn"
UI_DIR="$WORK/ui"
LOG_DIR="$WORK/logs"
mkdir -p "$LOG_DIR"

if [ ! -x "$VENV_UVICORN" ]; then
    echo "Missing $VENV_UVICORN — install FastAPI & Uvicorn in $WORK/.ui_venv first."
    exit 1
fi

cleanup() {
    echo ""
    echo "Stopping NSE Paper Trading Terminal..."
    [ -n "${API_PID:-}" ] && kill "$API_PID" 2>/dev/null || true
    [ -n "${UI_PID:-}" ] && kill "$UI_PID" 2>/dev/null || true
    exit 0
}
trap cleanup INT TERM EXIT

cd "$WORK"
echo "Starting FastAPI backend on http://127.0.0.1:8055 ..."
"$VENV_UVICORN" ui_api:app --host 127.0.0.1 --port 8055 > "$LOG_DIR/ui_api.log" 2>&1 &
API_PID=$!

# Wait briefly for API readiness
for _ in $(seq 1 20); do
    if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8055/api/status', timeout=2)" 2>/dev/null; then
        break
    fi
    sleep 0.5
done

cd "$UI_DIR"
if [ ! -d "$UI_DIR/dist" ]; then
    npm run build
fi

echo "Starting UI server on http://127.0.0.1:5173 ..."
npm run dev -- --host 127.0.0.1 --port 5173 > "$LOG_DIR/ui_web.log" 2>&1 &
UI_PID=$!

echo ""
echo "========================================================="
echo "  NSE PAPER TRADING TERMINAL IS RUNNING"
echo "  UI:   http://127.0.0.1:5173"
echo "  API:  http://127.0.0.1:8055/docs"
echo "  Logs: $LOG_DIR/ui_api.log & $LOG_DIR/ui_web.log"
echo "  Press Ctrl+C to stop both servers."
echo "========================================================="

wait "$API_PID" "$UI_PID"
