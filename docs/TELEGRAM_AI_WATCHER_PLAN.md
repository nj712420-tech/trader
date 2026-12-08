# NSE Paper Trading Terminal — Telegram Watcher & On-Demand AI Plan

> Status: Design Document (Saved prior to implementation)
> Target Workspace: `/home/dtp202505-u03/nse_trading`

---

## 1. Goal & Core Design Principles

1. **Zero Wasted AI Calls:** Do **NOT** call an LLM on every 2-second price tick or every 25-second `/api/ideas` refresh. Use deterministic Python (`angel_feed.py`, `nse_signal_filters.py`, `nse_confluence.py`, `nse_timemachine.py`) for scanning, scoring, risk sizing, and watching.
2. **Event-Driven On-Demand AI:** Invoke AI **only** when:
   - A user-subscribed Watch Alert triggers on real-time market conditions, OR
   - The user explicitly clicks **Ask AI Review** / sends `/ai <symbol>` in Telegram.
3. **100% Deterministic Fallback:** If the AI API times out, hits rate limits, or has no API key configured, seamlessly fall back to re-running the live Python rulebook against the latest candle/tick and tag the Telegram alert `[Fallback Rulebook Re-Confirmed]`.
4. **Human Approval Gate:** Alerts recommend exact entry range, SL, Target, and auto-sized Lots/Qty — execution still requires one tap (`🚀 Paper Execute Now`) or remains paper-only.

---

## 2. End-to-End 4-Stage Workflow

```
[Stage 1: Morning Setup Radar (09:35 - 09:45 IST)]
  - Scans Nifty 50 Options (CE/PE) & liquid NSE Equities after 09:15-09:30 OR closes
  - Filters candidates with Confluence Score >= 75/100 (or top Options B+/A+)
  - Sends summary to Telegram with Inline Buttons:
      [ Set Auto-Watch Alert ]   [ Ask AI Review ]   [ Ignore ]
          │
          ▼
[Stage 2: Background Conditional Watch Engine (`trade_watches` SQLite + Angel Ticks)]
  - Stores user watch rules (e.g. "Watch 26000 CE: Spot >= 26050, Time >= 13:15 IST, FutVol >= 1.5x")
  - Polls Angel One live WebSocket/REST memory cache every 5-10s (0 LLM cost while waiting)
          │
          ▼ (Conditions Met!)
[Stage 3: Trigger-Time Re-Confirmation (AI + Deterministic Fallback)]
  - Collects fresh snapshot: live Spot/Option LTP, Fut VWAP & Vol Ratio, 5m/15m EMA,
    Heavyweight Breadth, Time Machine odds, and recent ticker headlines
  - Primary: Calls AI Reviewer (`5s` timeout) -> CONFIRM / CAUTION / ABORT + 2-line rationale
  - Fallback (if AI fails/absent): Python re-evaluates SETTLE, VWAP VETO, Volume, Score >= 75
          │
          ▼
[Stage 4: Final Actionable Telegram Alert]
  - Sends live Entry Range, ATR-14 / OR-Mid SL, 1:2 RR Target, Safe Lots/Qty
  - Buttons: [ 🚀 Paper Execute Now ]  [ Keep Watching ]  [ Cancel ]
```

---

## 3. Component Specification

### A. Telegram Long-Polling Bot (`telegram_bot.py`)
Uses Telegram Bot API `getUpdates` locally (no public HTTPS server or port forwarding required).
- **Commands:**
  - `/start`, `/status` — Market status, Angel feed health, daily realized P&L & remaining risk
  - `/ideas` — Fetch current top Options & Equity setups with Confluence scores
  - `/watch <contract_or_sym> <trigger_price> [after HH:MM]` — Add custom conditional watch
  - `/watches` — List & cancel active watches
  - `/ai <contract_or_sym>` — Explicitly run AI Re-Confirmation on current live market state
- **Callback Buttons:**
  - `watch:<idea_id>` — Creates automated watch rule for that setup's trigger/reclaim level
  - `ai:<idea_id>` — Runs explicit on-demand AI second opinion
  - `exec:<trade_token>` — Calls `/api/trade/execute` (`MARKET`, `auto_size=true`) and replies with fill price, slippage, and qty

### B. Persistent Watch Table (`trade_watches` in SQLite)
- `id` INTEGER PRIMARY KEY
- `mode` TEXT (`options` | `equity`)
- `symbol` TEXT, `strike` INTEGER, `option_type` TEXT, `expiry` TEXT
- `min_time_ist` TEXT (e.g. `13:15`)
- `trigger_type` TEXT (`ABOVE_SPOT` | `BELOW_SPOT` | `PULLBACK_ZONE`)
- `trigger_price` REAL, `zone_low` REAL, `zone_high` REAL
- `min_fut_vol_x` REAL DEFAULT `1.5`
- `require_ema5m_reclaim` INTEGER DEFAULT `1`
- `min_score` INTEGER DEFAULT `75`
- `use_ai_confirm` INTEGER DEFAULT `1`
- `status` TEXT (`ACTIVE` | `TRIGGERED` | `EXPIRED` | `CANCELLED`)
- `created_at` TEXT, `triggered_at` TEXT, `last_note` TEXT

### C. On-Demand AI Reviewer (`ai_reviewer.py`)
- **Strict Grounding:** AI receives ONLY structured JSON facts (never guesses prices):
  - `confluence` (`score`, `vwap_veto`, `breadth`, `15m_ema`, `5m_ema`, `pdh/pdl`, `warnings`)
  - `time_machine` (`p_target`, `p_stop`, `avg_R`, `60d history`)
  - `option_meta` (`0-DTE flag`, `delta`, `entry_range`, `stop_alternatives`)
  - `headlines` (top 3 headlines if available)
- **Strict JSON Output Schema:**
  - `verdict`: `"CONFIRM"` | `"CAUTION"` | `"AVOID"`
  - `headline`: max 12 words
  - `reasons`: 2 concise bullet points citing exact numbers
  - `suggested_stop_mode`: `"or_mid"` | `"atr14"` | `"or_low"`
- **Deterministic Fallback Contract:**
  - Triggered automatically on missing `AI_API_KEY`, HTTP error, timeout `> 5s`, or malformed JSON.
  - Passes ONLY if `settle_ok`, `not vwap_veto`, `vol_confirmed`, `score >= min_score`, `room_to_run_ok`, and `spot` aligned with 5m EMA-20; returns `"CONFIRM"` or `"CAUTION"` with rule-based reasons.

---

## 4. Environment Configuration (`.env`)

```env
# Existing Angel One keys...
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=

# Optional AI Co-Pilot (fallback runs automatically if blank)
AI_PROVIDER=gemini   # or openai
AI_API_KEY=
AI_MODEL=gemini-2.5-flash
```

---

## 5. Exact Discrepancy Fix Plan (Option Chain First, Equities Second)

### Phase A — Nifty Option Chain Fixes (`nse_confluence.py`, `nse_nifty_options.py`, `ui_api.py`, `TradeIdeasPanel.jsx`)

1. **Fix Time Machine Spot Risk Mismatch (`_make_option_idea` in `ui_api.py`):**
   - **Bug:** `_make_option_idea` sends raw `abs(spot_ref - OR_Mid)` (e.g. `125` pts -> `250` pt 1:2 target) into `ntm.evaluate_trade_odds`, even when `size_option_trade` clamped the actual Option SL to `30%` of premium (`~28.4` implied spot pts / `~56.8` pt 1:2 target). This caused valid trades to show `p_target = 0.6%` (`LOW ODDS`).
   - **Fix:** Compute Time Machine stop distance from the **actual sized option trade's implied spot risk** `(sized["entry"] - sized["stop"]) / max(0.25, abs(delta))`, bounded safely by `spot_move_sl`, so Time Machine tests the real spot move required to hit the option target.

2. **Separate `OR Mid`, `OR Low`, and `ATR-14` Option Stops (`ui_api.py` + `nse_nifty_options.py`):**
   - **Bug:** `size_option_trade` clamps default stops inside `18%–30%` of premium. When both `OR Mid` (`125` spot pts) and `1.5 * ATR14` (`42` spot pts) convert to `> 30%`, `or_mid`, `or_low`, and `atr14` collapse into the exact same price (e.g. `₹27.45`).
   - **Fix:** Map `ATR-14` using `1.0 * spot_atr14 * abs(delta)` into a tighter volatility stop passed via `custom_sl` (e.g. `12%–24%` floor/cap vs `OR Mid`'s `22%–32%`), ensuring the Order Ticket switcher gives distinct `OR Mid` vs `ATR-14` stop levels.

3. **5m `EMA-20` Pullback Guard (`WAIT_5M_EMA_RECLAIM`) (`nse_confluence.py` & `ui_api.py`):**
   - **Bug:** If Spot breaks OR High at `09:35` (`25,957`), rallies to `26,142`, and pulls back to `26,035` (below 5m `EMA-20` `26,047`), Options primary status still stayed active without flagging pullback risk or setting a reclaim trigger.
   - **Fix:** Pass `ema20_5m` into `evaluate_confluence`. When `CE` spot `< ema20_5m` (or `PE` spot `> ema20_5m`), mark status `PULLBACK` / `WAIT_RECLAIM`, set `spot_trigger` to reclaim level `max(or_high, ema20_5m)`, append `"WAIT_5M_EMA_RECLAIM"` warning, and adjust Score 1 (`orb_settle`) down from `12` to `8`.

4. **`0-DTE` Expiry Day Theta Caution & `1-ITM` Preference (`nse_confluence.py` & `ui_api.py`):**
   - **Bug:** On Tuesday `0-DTE` expiry (`exp_date == today`), ATM options (`abs(delta) < 0.50`, e.g. `26050 CE` at `₹39`) decay rapidly during chop yet ranked equally/higher than safer `1-ITM` (`26000 CE` at `₹68`).
   - **Fix:** Pass `is_expiry_day` and `option_delta` to `evaluate_confluence`; after `11:30 IST` on expiry day, append `"ZERO_DTE_THETA"` warning and apply a `-6` theta adjustment to ATM/OTM strikes (`abs(delta) < 0.50`), letting `ITM1` rank appropriately higher when safer.

5. **UI Pills (`TradeIdeasPanel.jsx`):**
   - Render amber/orange pills for `WAIT_5M_EMA_RECLAIM` and `ZERO_DTE_THETA`, and `PULLBACK` status styling cleanly.

### Phase B — Equity Confluence Fixes (After Phase A)
- Pass live `spot_price = last_px` (instead of morning `entry_price`) into Equity `evaluate_confluence` to stop false `VWAP_VETO` on afternoon trend leaders (`TITAN`, `ATHERENERG`).
- Flag `FAILED_ORB` / `PULLBACK` if current live price falls back below `OR High` (`HAL.NS`).

### Phase C — `ai_reviewer.py` & `telegram_bot.py` Rollout
- **Step C1:** Implement `ai_reviewer.py` with strict structured JSON contract and automatic Python rulebook fallback (`CONFIRM` / `CAUTION` / `AVOID`).
- **Step C2:** Implement `telegram_bot.py` (`getUpdates` long-polling + Morning Radar + `trade_watches` SQLite watcher + inline execution hooks).
- **Step C3:** Verify end-to-end with dry-run simulated ticks, fallback mode (no AI key), and live Telegram delivery.**
