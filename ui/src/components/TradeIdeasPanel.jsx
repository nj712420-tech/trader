import React, { useState } from 'react'
import { ArrowUpRight, Check, Lightbulb, RotateCcw, Sparkles, Target, TrendingDown, TrendingUp } from 'lucide-react'
import { formatINR, formatNum } from '../utils/format'

export default function TradeIdeasPanel({
  mode,
  strikeMode,
  onStrikeModeChange,
  ideasData,
  loading,
  error,
  onSelectIdea,
  onSelectSymbolForChart,
  onSyncLtp,
  onClearLtp,
}) {
  const ideas = ideasData?.ideas || []
  const insight = ideasData?.insight
  const [ltpDrafts, setLtpDrafts] = useState({})

  return (
    <aside className="flex flex-col rounded-xl border border-[#1E2636] bg-[#121722] overflow-hidden h-full">
      {/* Panel Header */}
      <div className="flex items-center justify-between border-b border-[#1E2636] px-3.5 py-2.5">
        <div className="flex items-center gap-2">
          <Lightbulb className="h-4 w-4 text-amber-400" />
          <h2 className="text-xs font-semibold uppercase tracking-wider text-slate-200">
            {mode === 'options' ? 'Nifty 50 Option Ideas' : 'NSE Equity Ideas'}
          </h2>
        </div>

        {mode === 'options' && (
          <div className="flex rounded-md border border-[#1E2636] bg-[#0B0E14] p-0.5">
            {['atm', 'itm1'].map((sm) => (
              <button
                key={sm}
                onClick={() => onStrikeModeChange(sm)}
                className={`px-2 py-0.5 text-[10px] font-semibold uppercase rounded transition cursor-pointer ${
                  strikeMode === sm ? 'bg-sky-500/20 text-sky-300' : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                {sm === 'atm' ? 'ATM' : '1-ITM'}
              </button>
            ))}
          </div>
        )}
      </div>

      {/* Market Insight Banner */}
      {insight && (
        <div className="border-b border-[#1E2636] bg-[#0B0E14]/70 px-3.5 py-2.5">
          <div className="flex items-center justify-between text-[10px] uppercase tracking-wider text-sky-400 mb-1">
            <span className="flex items-center gap-1 font-semibold">
              <Sparkles className="h-3 w-3" />
              Market Insight
            </span>
            <span className="font-mono-num text-slate-500">
              {ideasData?.generated_at?.slice(11, 19)} IST
            </span>
          </div>
          <p className="text-[11px] leading-relaxed text-slate-300">{insight.headline}</p>
        </div>
      )}

      {/* Ideas Feed */}
      <div className="flex-1 overflow-y-auto p-3 space-y-3">
        {loading && ideas.length === 0 && (
          <div className="rounded-lg border border-[#1E2636] bg-[#0B0E14] p-4 text-center text-xs text-slate-400">
            Scanning live setups & calculating risk...
          </div>
        )}
        {error && (
          <div className="rounded-lg border border-red-500/40 bg-red-950/40 p-3 text-xs text-red-200">
            {error}
          </div>
        )}
        {!loading && !error && ideas.length === 0 && (
          <div className="rounded-lg border border-[#1E2636] bg-[#0B0E14] p-4 text-center text-xs text-slate-400">
            No qualifying setups within current risk rules. Click <strong>Insight</strong> to re-scan.
          </div>
        )}

        {ideas.map((idea) => {
          const isTriggered = idea.status === 'TRIGGERED'
          const isSetup = idea.status === 'SETUP'
          const isWeakVol = idea.status === 'WEAK_VOL'
          const isBear = idea.option_type === 'PE'
          const badgeClass = isTriggered
            ? 'bg-emerald-500/15 text-emerald-300 border-emerald-500/40'
            : isSetup
            ? 'bg-cyan-500/15 text-cyan-300 border-cyan-500/40'
            : isWeakVol
            ? 'bg-orange-500/15 text-orange-300 border-orange-500/40'
            : idea.status === 'WAITING' || idea.status === 'WATCH'
            ? 'bg-amber-500/15 text-amber-300 border-amber-500/40'
            : 'bg-sky-500/15 text-sky-300 border-sky-500/40'
          const tm = idea.time_machine
          const tmClass =
            tm?.verdict === 'STRONG_EDGE'
              ? 'border-emerald-500/35 bg-emerald-500/10 text-emerald-300'
              : tm?.verdict === 'LOW_ODDS'
              ? 'border-red-500/35 bg-red-500/10 text-red-300'
              : 'border-[#1E2636] bg-[#121722] text-slate-300'
          const conf = idea.confluence
          const confBadgeClass = !conf
            ? ''
            : conf.rating_short === 'A+'
            ? 'border-emerald-500/45 bg-emerald-500/15 text-emerald-300'
            : conf.rating_short === 'B'
            ? 'border-cyan-500/45 bg-cyan-500/15 text-cyan-300'
            : 'border-red-500/40 bg-red-500/15 text-red-300'
          const roomWarn =
            conf && !conf.room_to_run_ok && conf.nearest_level
              ? `NEAR ${conf.nearest_level}`
              : null
          const draft = ltpDrafts[idea.id] ?? ''

          return (
            <div
              key={idea.id}
              className="rounded-lg border border-[#1E2636] bg-[#0B0E14] p-3 hover:border-slate-600/80 transition"
            >
              {/* Card Header */}
              <div className="flex items-start justify-between gap-2">
                <div>
                  <div className="flex items-center gap-1.5 flex-wrap">
                    <span className={`px-1.5 py-0.5 text-[10px] font-semibold rounded border ${badgeClass}`}>
                      {idea.status}
                    </span>
                    {conf && (
                      <span
                        title={`Confluence: ${conf.rating} (${conf.score}/100) • ORB ${conf.breakdown?.orb_settle ?? 0}/20 + FutVWAP ${conf.breakdown?.futures_vwap_vol ?? 0}/25 + Breadth ${conf.breakdown?.breadth_sync ?? 0}/20 + TM ${conf.breakdown?.time_machine ?? 0}/20 + 15m/Room ${conf.breakdown?.mtf_room ?? 0}/15`}
                        className={`px-1.5 py-0.5 text-[10px] font-bold font-mono-num rounded border ${confBadgeClass}`}
                      >
                        {conf.rating_short} ({conf.score}/100)
                      </span>
                    )}
                    {idea.option_type && (
                      <span
                        className={`inline-flex items-center gap-0.5 px-1.5 py-0.5 text-[10px] font-semibold rounded ${
                          isBear ? 'bg-red-500/15 text-red-300' : 'bg-emerald-500/15 text-emerald-300'
                        }`}
                      >
                        {isBear ? <TrendingDown className="h-2.5 w-2.5" /> : <TrendingUp className="h-2.5 w-2.5" />}
                        {idea.option_type}
                      </span>
                    )}
                    {idea.mode === 'options' && (
                      <span
                        title={idea.source_detail}
                        className={`px-1.5 py-0.5 text-[9px] font-semibold rounded border ${
                          idea.is_estimated
                            ? 'bg-amber-500/15 text-amber-300 border-amber-500/40'
                            : 'bg-emerald-500/15 text-emerald-300 border-emerald-500/40'
                        }`}
                      >
                        {idea.source}
                      </span>
                    )}
                    {idea.vol_flag && idea.vol_flag !== 'WAIT' && (
                      <span
                        title={idea.vol_label || ''}
                        className={`px-1.5 py-0.5 text-[9px] font-semibold rounded border ${
                          idea.vol_confirmed
                            ? 'bg-emerald-500/15 text-emerald-300 border-emerald-500/40'
                            : 'bg-orange-500/15 text-orange-300 border-orange-500/40'
                        }`}
                      >
                        {idea.vol_confirmed ? 'Vol/Momentum OK' : 'Weak Vol'}
                      </span>
                    )}
                    {idea.mode === 'equity' &&
                      (idea.setups || [])
                        .filter((s) => s !== 'orb_watch')
                        .slice(0, 2)
                        .map((s) => (
                          <span
                            key={s}
                            className="px-1.5 py-0.5 text-[9px] font-medium uppercase rounded border border-sky-500/30 bg-sky-500/10 text-sky-300"
                          >
                            {s.replace(/_/g, ' ')}
                          </span>
                        ))}
                  </div>
                  <button
                    onClick={() => onSelectSymbolForChart(idea.symbol)}
                    className="mt-1 text-left text-sm font-semibold text-slate-100 hover:text-sky-300 transition flex items-center gap-1 cursor-pointer"
                  >
                    {idea.title}
                    <ArrowUpRight className="h-3.5 w-3.5 text-slate-500" />
                  </button>
                </div>

                <button
                  onClick={() => onSelectIdea(idea)}
                  className="shrink-0 rounded-md bg-emerald-500 hover:bg-emerald-400 px-3 py-1.5 text-xs font-semibold text-slate-950 transition cursor-pointer"
                >
                  Trade
                </button>
              </div>

              {/* Price Grid */}
              <div className="mt-2.5 grid grid-cols-3 gap-1.5 rounded-md border border-[#1E2636] bg-[#121722] p-2 text-[11px] font-mono-num">
                <div>
                  <div className="text-[10px] text-slate-400">
                    Entry Range {idea.is_estimated ? '(EST)' : ''}
                  </div>
                  <div className={`font-semibold leading-tight ${idea.is_estimated ? 'text-amber-300' : 'text-sky-300'}`}>
                    {idea.entry_range_low != null && idea.entry_range_high != null ? (
                      <>
                        <span>{formatINR(idea.entry_range_low)}–{formatINR(idea.entry_range_high)}</span>
                        <div className="text-[9px] text-slate-500 font-normal">
                          Ref {formatINR(idea.entry_price)}
                        </div>
                      </>
                    ) : (
                      formatINR(idea.entry_price)
                    )}
                  </div>
                </div>
                <div>
                  <div className="text-[10px] text-slate-400">Stop Loss</div>
                  <div className="font-semibold text-red-400">{formatINR(idea.stop_loss)}</div>
                </div>
                <div>
                  <div className="text-[10px] text-slate-400">Target (1:{idea.rr_ratio})</div>
                  <div className="font-semibold text-emerald-400">{formatINR(idea.target_price)}</div>
                </div>
              </div>

              {/* Risk / Reward / Sizing Metrics */}
              <div className="mt-2 grid grid-cols-2 gap-x-3 gap-y-1 text-[11px] font-mono-num">
                <div className="flex justify-between text-slate-400">
                  <span>{idea.mode === 'options' ? 'Lots / Qty:' : 'Shares:'}</span>
                  <span className="text-slate-200">
                    {idea.mode === 'options' ? `${idea.lots}L (${idea.qty})` : `${idea.qty} sh`}
                  </span>
                </div>
                <div className="flex justify-between text-slate-400">
                  <span>Capital:</span>
                  <span className="text-slate-200">{formatINR(idea.capital_required)}</span>
                </div>
                <div className="flex justify-between text-slate-400">
                  <span>Max Loss:</span>
                  <span className="text-red-400 font-medium">-{formatINR(idea.expected_max_loss_net)}</span>
                </div>
                <div className="flex justify-between text-slate-400">
                  <span>Exp Profit:</span>
                  <span className="text-emerald-400 font-medium">+{formatINR(idea.expected_profit_net)}</span>
                </div>
                <div className="flex justify-between text-slate-400">
                  <span>Est. Charges:</span>
                  <span className="text-slate-300">{formatINR(idea.est_charges)}</span>
                </div>
                {idea.mode === 'options' && (
                  <div className="flex justify-between text-slate-400">
                    <span>IV / Delta:</span>
                    <span className="text-slate-300">
                      {formatNum(idea.iv, 1)}% / {idea.delta >= 0 ? '+' : ''}{formatNum(idea.delta, 2)}
                    </span>
                  </div>
                )}
              </div>

              {/* 60-Day Time Machine Odds & Edge Strip */}
              {tm && tm.available && (
                <div
                  title={
                    tm.history
                      ? `${tm.basis} • ${tm.replays} Monte Carlo runs • 60d History: ${tm.history.triggered}/${tm.history.sessions} triggered (${tm.history.win_rate}% green, Avg R ${tm.history.avg_R >= 0 ? '+' : ''}${tm.history.avg_R})`
                      : `${tm.basis} • ${tm.replays} Monte Carlo runs`
                  }
                  className={`mt-2 flex items-center justify-between gap-1.5 rounded border px-2 py-1 text-[10px] font-mono-num ${tmClass}`}
                >
                  <span>
                    Win: <strong>{tm.p_target}%</strong> | Stop: <strong>{tm.p_stop}%</strong> | Avg R:{' '}
                    <strong>{tm.avg_R >= 0 ? '+' : ''}{tm.avg_R}</strong>
                  </span>
                  <span className="font-sans font-bold tracking-wide text-[9px]">{tm.verdict_label}</span>
                </div>
              )}

              {/* Confluence Guardrail Pills */}
              {conf && (
                <div className="mt-1.5 flex flex-wrap items-center gap-1 text-[9px] font-semibold">
                  {(idea.mode === 'options' ? conf.futures_vwap != null : (conf.vwap_ok || conf.vwap_veto)) && (
                    <span
                      title={
                        idea.mode === 'options'
                          ? `Futures LTP ${conf.futures_ltp ?? '-'} vs VWAP ${conf.futures_vwap}${conf.futures_vol_x != null ? ` (${conf.futures_vol_x}x vol)` : ''}`
                          : `Stock vs Intraday VWAP`
                      }
                      className={`px-1.5 py-0.5 rounded border ${
                        conf.vwap_veto
                          ? 'border-red-500/45 bg-red-500/15 text-red-300'
                          : 'border-emerald-500/35 bg-emerald-500/10 text-emerald-300'
                      }`}
                    >
                      {conf.vwap_veto ? 'VWAP VETO' : idea.mode === 'options' ? 'FUT VWAP OK' : 'VWAP OK'}
                    </span>
                  )}
                  {conf.breadth_aligned && conf.breadth_aligned !== 'N/A' && (
                    <span
                      title={`Heavyweights & Bank Nifty sync: ${conf.breadth_aligned}`}
                      className={`px-1.5 py-0.5 rounded border ${
                        conf.breadth_ok
                          ? 'border-emerald-500/35 bg-emerald-500/10 text-emerald-300'
                          : 'border-slate-600 bg-[#121722] text-slate-300'
                      }`}
                    >
                      BREADTH {conf.breadth_aligned}
                    </span>
                  )}
                  {conf.ema20_15m != null && (
                    <span
                      title={`15m EMA-20: ${conf.ema20_15m}`}
                      className={`px-1.5 py-0.5 rounded border ${
                        conf.mtf_15m_ok
                          ? 'border-emerald-500/35 bg-emerald-500/10 text-emerald-300'
                          : 'border-amber-500/40 bg-amber-500/10 text-amber-300'
                      }`}
                    >
                      {conf.mtf_15m_ok ? '15M EMA OK' : 'VS 15M EMA'}
                    </span>
                  )}
                  {conf.midday_chop && (
                    <span
                      title="Midday chop window (11:30–13:15 IST): min vol raised to 1.8x"
                      className="px-1.5 py-0.5 rounded border border-amber-500/45 bg-amber-500/15 text-amber-300"
                    >
                      MIDDAY CHOP
                    </span>
                  )}
                  {roomWarn && (
                    <span
                      title={`Room to ${conf.nearest_level} (${conf.nearest_level_price}) is ${conf.room_r}R (< 1R)`}
                      className="px-1.5 py-0.5 rounded border border-red-500/45 bg-red-500/15 text-red-300"
                    >
                      {roomWarn}
                    </span>
                  )}
                </div>
              )}

              {/* Inline Real LTP Sync for Options */}
              {idea.mode === 'options' && (
                <div className="mt-2 pt-2 border-t border-[#1E2636]/70 flex items-center gap-1.5">
                  <input
                    type="number"
                    step="0.05"
                    placeholder="Sync Real LTP ₹"
                    value={draft}
                    onChange={(e) => setLtpDrafts((p) => ({ ...p, [idea.id]: e.target.value }))}
                    className="flex-1 min-w-0 rounded border border-[#1E2636] bg-[#121722] px-2 py-1 text-[10px] font-mono-num text-slate-200 focus:border-sky-500 focus:outline-none"
                  />
                  <button
                    type="button"
                    disabled={!draft || Number(draft) <= 0}
                    onClick={() => {
                      onSyncLtp({
                        strike: idea.strike,
                        option_type: idea.option_type,
                        expiry: idea.expiry,
                        ltp: Number(draft),
                      })
                      setLtpDrafts((p) => ({ ...p, [idea.id]: '' }))
                    }}
                    className="inline-flex items-center gap-1 rounded bg-sky-500/20 hover:bg-sky-500/35 disabled:opacity-40 border border-sky-500/40 px-2 py-1 text-[10px] font-semibold text-sky-300 transition cursor-pointer"
                  >
                    <Check className="h-2.5 w-2.5" />
                    Sync LTP
                  </button>
                  {!idea.is_estimated && (idea.source === 'LIVE LTP' || idea.source === 'MANUAL_LTP') && (
                    <button
                      type="button"
                      title="Reset synced LTP back to automatic NSE / EST (BS)"
                      onClick={() => onClearLtp(idea.strike, idea.option_type, idea.expiry)}
                      className="rounded border border-[#1E2636] bg-[#121722] p-1 text-slate-400 hover:text-slate-200 cursor-pointer"
                    >
                      <RotateCcw className="h-3 w-3" />
                    </button>
                  )}
                </div>
              )}

              {/* Rationale */}
              <div className="mt-2 pt-2 border-t border-[#1E2636]/70 text-[11px] leading-snug text-slate-400 flex items-start gap-1.5">
                <Target className="h-3 w-3 shrink-0 mt-0.5 text-slate-500" />
                <span>{idea.rationale}</span>
              </div>
            </div>
          )
        })}
      </div>
    </aside>
  )
}
