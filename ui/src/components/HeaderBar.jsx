import React, { useEffect, useState } from 'react'
import { Activity, Clock, Radio, RefreshCw, ShieldAlert, Sparkles } from 'lucide-react'
import { formatINR } from '../utils/format'

export default function HeaderBar({
  status,
  mode,
  onModeChange,
  refreshMinutes,
  onRefreshMinutesChange,
  autoRefresh,
  onToggleAutoRefresh,
  countdownSec,
  onInsightClick,
  insightLoading,
  lastTickMs,
  lastTickIst,
  livePolling,
  onToggleLivePolling,
}) {
  const [clockText, setClockText] = useState('')
  const [tickAgeSec, setTickAgeSec] = useState(null)

  useEffect(() => {
    const tick = () => {
      const now = new Date()
      setClockText(
        now.toLocaleTimeString('en-IN', {
          timeZone: 'Asia/Kolkata',
          hour: '2-digit',
          minute: '2-digit',
          second: '2-digit',
          hour12: false,
        }) + ' IST'
      )
      if (lastTickMs) {
        setTickAgeSec(Math.max(0, Math.floor((Date.now() - lastTickMs) / 1000)))
      }
    }
    tick()
    const id = setInterval(tick, 1000)
    return () => clearInterval(id)
  }, [lastTickMs])

  const marketOpen = status?.market?.open
  const angelConnected = Boolean(status?.connected || status?.data_source === 'ANGEL_SMARTAPI_LIVE')
  const angelStatus = status?.angel_feed || {}
  const angelTooltip = angelConnected
    ? `Angel One SmartAPI Live (${angelStatus.ws_connected ? 'SmartWebSocketV2 + REST' : 'REST polling'})${status?.last_tick_ist ? ` • Last tick ${status.last_tick_ist}` : ''}`
    : `Fallback / Black-Scholes Mode (${angelStatus.error || 'Add Angel One credentials in .env for real-time NSE LTPs'})`
  const capital = status?.config?.capital_inr ?? 200000
  const riskUsed = status?.risk?.committed_risk ?? 0
  const riskMax = status?.config?.max_daily_loss_inr ?? 4000
  const riskPct = Math.min(100, Math.round((riskUsed / Math.max(1, riskMax)) * 100))

  const mm = String(Math.floor(countdownSec / 60)).padStart(2, '0')
  const ss = String(countdownSec % 60).padStart(2, '0')

  return (
    <header className="border-b border-[#1E2636] bg-[#121722] px-4 py-2.5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        {/* Left: Brand, Live Clock & Tick Freshness */}
        <div className="flex flex-wrap items-center gap-2.5">
          <div className="flex items-center gap-2">
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-emerald-500/15 border border-emerald-500/30 text-emerald-400">
              <Activity className="h-4 w-4" />
            </div>
            <div>
              <div className="text-sm font-semibold tracking-tight text-slate-100">
                NSE PAPER TERMINAL
              </div>
              <div className="text-[11px] text-slate-400">
                Paper Trading Only • Flat by {status?.config?.flat_by || '15:10'} IST
              </div>
            </div>
          </div>

          <div className="h-6 w-px bg-[#1E2636] hidden sm:block" />

          <div className="flex items-center gap-2 rounded-lg border border-[#1E2636] bg-[#0B0E14] px-2.5 py-1.5">
            <span
              className={`h-2 w-2 rounded-full ${
                marketOpen ? 'bg-emerald-400 animate-pulse' : 'bg-amber-400'
              }`}
            />
            <span
              className={`text-xs font-semibold ${
                marketOpen ? 'text-emerald-400' : 'text-amber-400'
              }`}
            >
              {marketOpen ? 'NSE OPEN' : status?.market?.phase || 'CLOSED'}
            </span>
            <span className="text-xs font-mono-num text-slate-300 flex items-center gap-1">
              <Clock className="h-3 w-3 text-slate-500" />
              {clockText}
            </span>
          </div>

          {/* Angel One SmartAPI Connection Badge */}
          <div
            title={angelTooltip}
            className={`flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[11px] font-semibold ${
              angelConnected
                ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300'
                : 'border-amber-500/40 bg-amber-500/10 text-amber-300'
            }`}
          >
            <span
              className={`h-2 w-2 rounded-full ${
                angelConnected ? 'bg-emerald-400 animate-pulse' : 'bg-amber-400'
              }`}
            />
            <span>{angelConnected ? 'ANGEL LIVE' : 'FALLBACK / EST'}</span>
          </div>

          {/* Decoupled 2s Live Tick Indicator */}
          <button
            onClick={onToggleLivePolling}
            title="Toggle fast 2-second price, MTM P&L & exit polling"
            className={`flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[11px] font-mono-num transition cursor-pointer ${
              livePolling
                ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-300'
                : 'border-[#1E2636] bg-[#0B0E14] text-slate-400'
            }`}
          >
            <Radio className={`h-3 w-3 ${livePolling ? 'text-emerald-400 animate-pulse' : 'text-slate-500'}`} />
            <span className="font-semibold">{livePolling ? 'LIVE 2s' : 'PAUSED'}</span>
            {lastTickIst && (
              <span className="text-slate-400">
                • {lastTickIst} ({tickAgeSec ?? 0}s ago)
              </span>
            )}
          </button>
        </div>

        {/* Center: Capital & Daily Risk Meter */}
        <div className="flex items-center gap-4 rounded-lg border border-[#1E2636] bg-[#0B0E14] px-3 py-1.5">
          <div>
            <div className="text-[10px] uppercase tracking-wider text-slate-400">Capital</div>
            <div className="text-xs font-semibold font-mono-num text-slate-100">
              {formatINR(capital)}
            </div>
          </div>
          <div className="h-6 w-px bg-[#1E2636]" />
          <div className="min-w-[165px]">
            <div className="flex items-center justify-between text-[10px] uppercase tracking-wider text-slate-400 mb-1">
              <span className="flex items-center gap-1">
                <ShieldAlert className="h-3 w-3 text-amber-400" />
                Daily Risk Used
              </span>
              <span className="font-mono-num text-slate-200">
                {formatINR(riskUsed)} / {formatINR(riskMax)}
              </span>
            </div>
            <div className="h-1.5 w-full rounded-full bg-[#1E2636] overflow-hidden">
              <div
                className={`h-full transition-all duration-300 ${
                  riskPct >= 85
                    ? 'bg-red-500'
                    : riskPct >= 50
                    ? 'bg-amber-400'
                    : 'bg-emerald-400'
                }`}
                style={{ width: `${riskPct}%` }}
              />
            </div>
          </div>
        </div>

        {/* Right: Mode Toggle, Ideas Refresh Timer & Insight Button */}
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex rounded-lg border border-[#1E2636] bg-[#0B0E14] p-0.5">
            <button
              onClick={() => onModeChange('options')}
              className={`px-2.5 py-1 text-xs font-medium rounded-md transition cursor-pointer ${
                mode === 'options'
                  ? 'bg-sky-500/20 text-sky-300 border border-sky-500/40'
                  : 'text-slate-400 hover:text-slate-200'
              }`}
            >
              Nifty CE/PE Options
            </button>
            <button
              onClick={() => onModeChange('equity')}
              className={`px-2.5 py-1 text-xs font-medium rounded-md transition cursor-pointer ${
                mode === 'equity'
                  ? 'bg-sky-500/20 text-sky-300 border border-sky-500/40'
                  : 'text-slate-400 hover:text-slate-200'
              }`}
            >
              NSE Stocks
            </button>
          </div>

          <div
            className="flex items-center gap-1.5 rounded-lg border border-[#1E2636] bg-[#0B0E14] px-2 py-1"
            title="Trade Ideas background scan interval (live prices/exits update every 3s independently)"
          >
            <RefreshCw
              className={`h-3.5 w-3.5 text-slate-400 ${insightLoading ? 'animate-spin text-sky-400' : ''}`}
            />
            <span className="text-[10px] text-slate-500 uppercase">Ideas</span>
            <select
              value={refreshMinutes}
              onChange={(e) => onRefreshMinutesChange(Number(e.target.value))}
              className="bg-transparent text-xs font-mono-num text-slate-200 focus:outline-none cursor-pointer"
              aria-label="Ideas auto-refresh interval"
            >
              <option value={2} className="bg-[#121722]">2m</option>
              <option value={5} className="bg-[#121722]">5m</option>
              <option value={10} className="bg-[#121722]">10m</option>
            </select>
            <button
              onClick={onToggleAutoRefresh}
              className={`px-1.5 py-0.5 rounded text-[11px] font-medium transition cursor-pointer ${
                autoRefresh
                  ? 'bg-sky-500/20 text-sky-300'
                  : 'bg-slate-700/50 text-slate-400'
              }`}
            >
              {autoRefresh ? `${mm}:${ss}` : 'Manual'}
            </button>
          </div>

          <button
            onClick={onInsightClick}
            disabled={insightLoading}
            className="flex items-center gap-1.5 rounded-lg bg-sky-500 hover:bg-sky-400 disabled:opacity-60 px-3 py-1.5 text-xs font-semibold text-slate-950 transition shadow-sm shadow-sky-500/20 cursor-pointer"
          >
            <Sparkles className="h-3.5 w-3.5" />
            {insightLoading ? 'Scanning...' : 'Insight'}
          </button>
        </div>
      </div>
    </header>
  )
}
