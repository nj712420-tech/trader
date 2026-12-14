import React, { useEffect, useState } from 'react'
import { AlertTriangle, Check, Minus, Plus, ShieldCheck, X } from 'lucide-react'
import { estimateEquityCharges, estimateFnoCharges, formatINR } from '../utils/format'

export default function OrderTicketModal({
  idea,
  status,
  onClose,
  onExecute,
  onSyncLtp,
  submitting,
  error,
}) {
  const isOptions = idea?.mode === 'options'
  const lotSize = idea?.lot_size || status?.config?.nifty_lot_size || 75

  const [orderType, setOrderType] = useState('MARKET')
  const [entryPrice, setEntryPrice] = useState('')
  const [stopLoss, setStopLoss] = useState('')
  const [targetPrice, setTargetPrice] = useState('')
  const [stopMode, setStopMode] = useState('or_mid')
  const [lotsOrQty, setLotsOrQty] = useState(1)
  const [autoSize, setAutoSize] = useState(true)
  const [recalcTarget, setRecalcTarget] = useState(true)
  const [liveQuote, setLiveQuote] = useState(null)
  const [forceAfterHours, setForceAfterHours] = useState(false)
  const [syncLtpDraft, setSyncLtpDraft] = useState('')

  useEffect(() => {
    if (!idea) return
    setOrderType('MARKET')
    setEntryPrice(String(idea.entry_price ?? ''))
    setStopLoss(String(idea.stop_loss ?? ''))
    setTargetPrice(String(idea.target_price ?? ''))
    setStopMode(idea.stop_mode || 'or_mid')
    setLotsOrQty(Number(isOptions ? idea.lots : idea.qty) || 1)
    setAutoSize(true)
    setRecalcTarget(true)
    setLiveQuote(null)
    setForceAfterHours(false)
    setSyncLtpDraft('')
  }, [idea, isOptions])

  // Poll fresh millisecond quote while MARKET Order Ticket is open
  useEffect(() => {
    if (!idea || orderType !== 'MARKET') return undefined
    let active = true
    const fetchLive = async () => {
      try {
        const params = new URLSearchParams({
          mode: idea.mode || 'options',
          symbol: idea.symbol || '^NSEI',
          fresh: '1',
        })
        if (idea.strike) params.set('strike', String(idea.strike))
        if (idea.option_type) params.set('option_type', idea.option_type)
        if (idea.expiry) params.set('expiry', idea.expiry)
        const r = await fetch(`/api/live-quote?${params.toString()}`)
        if (!r.ok || !active) return
        const q = await r.json()
        if (active && q?.price > 0) {
          setLiveQuote(q)
        }
      } catch {
        // ignore transient errors while polling modal quote
      }
    }
    fetchLive()
    const id = window.setInterval(fetchLive, 1500)
    return () => {
      active = false
      window.clearInterval(id)
    }
  }, [idea, orderType])

  const slNum = Number(stopLoss) || 0
  const maxLossTrade = Number(status?.config?.max_loss_per_trade_inr ?? 2000)
  const availCap = Number(status?.risk?.available_capital ?? 200000)

  const liveFillPx = orderType === 'MARKET' ? (liveQuote?.price ?? idea?.entry_price ?? 0) : Number(entryPrice || 0)
  const entryNum = Number(liveFillPx) || 0

  // Preview auto-sized qty & 1:2 RR target cleanly when MARKET live fill moves
  const effectiveQtyPreview = (() => {
    if (!idea || !autoSize || orderType !== 'MARKET' || entryNum <= 0) {
      return Number(lotsOrQty) || 1
    }
    const tick = isOptions ? 0.05 : entryNum < 250 ? 0.01 : 0.05
    const effSl = entryNum > slNum + tick ? slNum : Math.max(tick, entryNum * 0.8)
    const rUnit = Math.max(tick, entryNum - effSl)
    if (isOptions) {
      const byRisk = Math.floor(maxLossTrade / (rUnit * lotSize))
      const byCap = Math.floor(availCap / (entryNum * lotSize))
      return Math.max(1, Math.min(byRisk || 1, byCap || 1))
    }
    const byRiskEq = Math.floor(maxLossTrade / rUnit)
    const byCapEq = Math.floor(availCap / entryNum)
    return Math.max(1, Math.min(byRiskEq || 1, byCapEq || 1))
  })()

  useEffect(() => {
    if (!idea || !autoSize || orderType !== 'MARKET' || entryNum <= 0) return
    setLotsOrQty(effectiveQtyPreview)
    if (recalcTarget && entryNum > slNum) {
      const tick = isOptions ? 0.05 : entryNum < 250 ? 0.01 : 0.05
      const nextT = Math.round(Math.ceil((entryNum + 2.0 * (entryNum - slNum)) / tick - 1e-9) * tick * 100) / 100
      setTargetPrice(String(nextT))
    }
  }, [effectiveQtyPreview, entryNum, slNum, autoSize, recalcTarget, orderType, isOptions, idea])

  if (!idea) return null

  const tgtNum = Number(targetPrice) || 0
  const qty = isOptions ? Math.max(1, Number(lotsOrQty) || 1) * lotSize : Math.max(1, Number(lotsOrQty) || 1)

  const capitalReq = entryNum * qty
  const chgSL = isOptions
    ? estimateFnoCharges(entryNum, Math.max(0.05, slNum), qty)
    : estimateEquityCharges(entryNum, Math.max(0.05, slNum), qty)
  const chgTgt = isOptions
    ? estimateFnoCharges(entryNum, Math.max(0.05, tgtNum), qty)
    : estimateEquityCharges(entryNum, Math.max(0.05, tgtNum), qty)

  const riskPts = Math.max(0, entryNum - slNum)
  const rewardPts = Math.max(0, tgtNum - entryNum)
  const expectedLossNet = riskPts * qty + chgSL
  const expectedProfitNet = rewardPts * qty - chgTgt
  const rr = riskPts > 0 ? (rewardPts / riskPts).toFixed(2) : '0.00'

  const maxDaily = status?.config?.max_daily_loss_inr ?? 4000
  const usedDaily = status?.risk?.committed_risk ?? 0
  const dailyProjected = usedDaily + expectedLossNet
  const dailyExceeded = dailyProjected > maxDaily
  const capExceeded = capitalReq > availCap
  const marketClosedOrCutoff = !status?.market?.can_enter

  const applyStopMode = (nextMode) => {
    setStopMode(nextMode)
    const altSl = idea?.stop_alternatives?.[nextMode]
    if (altSl != null && Number(altSl) > 0 && Number(altSl) < entryNum) {
      const tick = isOptions ? 0.05 : entryNum < 250 ? 0.01 : 0.05
      const rawTgt = entryNum + 2.0 * (entryNum - Number(altSl))
      const roundedTgt = Math.round((Math.ceil(rawTgt / tick - 1e-9) * tick) * 100) / 100
      setStopLoss(String(altSl))
      setTargetPrice(String(roundedTgt))
      setRecalcTarget(true)
    }
  }

  const gateReasons = () => {
    const out = []
    const c = idea?.confluence
    const tm = idea?.time_machine
    if (c && c.score != null && Number(c.score) < 60) out.push(`Confluence score ${c.score} (<60, ${c.rating || 'SKIP'})`)
    if (tm && String(tm.verdict || '').toUpperCase() === 'LOW_ODDS') out.push('Time Machine: LOW ODDS')
    if (c && c.vwap_veto) out.push('VWAP veto active')
    if (c && Array.isArray(c.warnings) && c.warnings.includes('WAIT_5M_EMA_RECLAIM')) out.push('Spot is on the wrong side of 5m EMA-20 (wait for reclaim)')
    if (c && Array.isArray(c.warnings) && c.warnings.includes('ZERO_DTE_THETA')) out.push('Expiry-day theta risk (delta < 0.50)')
    return out
  }

  const buildSnapshot = () => ({
    idea_id: idea?.id,
    title: idea?.title,
    status: idea?.status,
    captured_at: new Date().toISOString(),
    spot_price: idea?.spot_price,
    delta: idea?.delta,
    expiry: idea?.expiry,
    source: idea?.source,
    is_estimated: idea?.is_estimated,
    stop_mode: stopMode,
    stop_alt_meta: idea?.stop_alt_meta?.[stopMode] ?? null,
    confluence: idea?.confluence ?? null,
    time_machine: idea?.time_machine ?? null,
  })

  const handleSubmit = (e) => {
    e.preventDefault()
    const _reasons = gateReasons()
    // Only ask when a gating reason exists in the data, but *only* for blocking-style reasons
    const _needsConfirm = _reasons.some((r) => /score|LOW ODDS|VWAP/.test(r))
    let _overrideAck = false
    if (_needsConfirm) {
      const ok = window.confirm(`Warnings on this setup:\n\n- ${_reasons.join('\n- ')}\n\nPlace the paper trade anyway?`)
      if (!ok) return
      _overrideAck = true
    }
    onExecute({
      mode: idea.mode,
      symbol: idea.symbol,
      strike: idea.strike,
      option_type: idea.option_type,
      expiry: idea.expiry,
      order_type: orderType,
      entry_price: orderType === 'MARKET' ? entryNum : Number(entryPrice),
      stop_loss: slNum,
      target_price: tgtNum,
      lots_or_qty: Number(lotsOrQty) || 1,
      lot_size: isOptions ? lotSize : 1,
      auto_size: orderType === 'MARKET' ? autoSize : false,
      recalc_target: orderType === 'MARKET' ? recalcTarget : false,
      stop_mode: stopMode,
      idea_entry_low: idea.entry_range_low ?? idea.entry_price,
      idea_entry_high: idea.entry_range_high ?? idea.entry_price,
      idea_entry_mid: idea.entry_price,
      idea_stop_price: idea.stop_loss,
      idea_target_price: idea.target_price,
      idea_qty: idea.qty,
      idea_expected_profit: idea.expected_profit_net,
      idea_expected_loss: idea.expected_max_loss_net,
      idea_source: idea.source,
      force: forceAfterHours,
      idea_snapshot: buildSnapshot(),
      override_ack: _overrideAck,
      notes: `UI ${orderType} [${stopMode.toUpperCase()}${autoSize ? '·AUTO' : ''}] ticket`,
    })
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 backdrop-blur-sm p-4">
      <div className="w-full max-w-md rounded-xl border border-[#1E2636] bg-[#121722] shadow-2xl overflow-hidden">
        {/* Modal Header */}
        <div className="flex items-center justify-between border-b border-[#1E2636] px-4 py-3">
          <div>
            <div className="flex items-center gap-2">
              <span className="text-[10px] font-semibold uppercase tracking-wider text-sky-400">
                Paper Order Ticket • {isOptions ? 'Nifty Options' : 'NSE Cash Equity'}
              </span>
              {isOptions && (
                <span
                  className={`px-1.5 py-0.5 rounded text-[9px] font-semibold border ${
                    idea.is_estimated
                      ? 'bg-amber-500/15 text-amber-300 border-amber-500/40'
                      : 'bg-emerald-500/15 text-emerald-300 border-emerald-500/40'
                  }`}
                >
                  {idea.source}
                </span>
              )}
            </div>
            <h3 className="text-sm font-semibold text-slate-100 mt-0.5">{idea.title}</h3>
          </div>
          <button
            onClick={onClose}
            className="rounded-lg p-1 text-slate-400 hover:bg-[#1E2636] hover:text-slate-100 transition cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="p-4 space-y-3.5">
          {/* Quick Sync Live Option LTP inside Ticket */}
          {isOptions && (
            <div className="rounded-lg border border-[#1E2636] bg-[#0B0E14] p-2.5 flex items-center justify-between gap-2">
              <div className="text-[11px] text-slate-400">
                {idea.is_estimated ? (
                  <span>Showing <strong className="text-amber-300">EST (BS)</strong>. Sync real NSE/broker LTP:</span>
                ) : (
                  <span>Synced <strong className="text-emerald-300">{idea.source}</strong>:</span>
                )}
              </div>
              <div className="flex items-center gap-1.5">
                <input
                  type="number"
                  step="0.05"
                  placeholder="Real LTP ₹"
                  value={syncLtpDraft}
                  onChange={(e) => setSyncLtpDraft(e.target.value)}
                  className="w-24 rounded border border-[#1E2636] bg-[#121722] px-2 py-1 text-xs font-mono-num text-slate-100 focus:border-sky-500 focus:outline-none"
                />
                <button
                  type="button"
                  disabled={!syncLtpDraft || Number(syncLtpDraft) <= 0}
                  onClick={async () => {
                    const val = Number(syncLtpDraft)
                    await onSyncLtp({
                      strike: idea.strike,
                      option_type: idea.option_type,
                      expiry: idea.expiry,
                      ltp: val,
                    })
                    setEntryPrice(String(val))
                    setSyncLtpDraft('')
                  }}
                  className="inline-flex items-center gap-1 rounded bg-sky-500/20 hover:bg-sky-500/35 disabled:opacity-40 border border-sky-500/40 px-2 py-1 text-[11px] font-semibold text-sky-300 cursor-pointer"
                >
                  <Check className="h-3 w-3" />
                  Sync
                </button>
              </div>
            </div>
          )}

          {/* Market vs Custom Price */}
          <div>
            <label className="block text-[11px] text-slate-400 mb-1">Order Price Mode</label>
            <div className="grid grid-cols-2 gap-1.5 rounded-lg border border-[#1E2636] bg-[#0B0E14] p-1">
              <button
                type="button"
                onClick={() => {
                  setOrderType('MARKET')
                  setAutoSize(true)
                  setRecalcTarget(true)
                }}
                className={`py-1.5 text-xs font-medium rounded-md transition cursor-pointer ${
                  orderType === 'MARKET'
                    ? 'bg-sky-500/20 text-sky-300 border border-sky-500/40'
                    : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                Live Fill ({formatINR(liveFillPx)})
              </button>
              <button
                type="button"
                onClick={() => {
                  setOrderType('LIMIT')
                  setAutoSize(false)
                  setRecalcTarget(false)
                }}
                className={`py-1.5 text-xs font-medium rounded-md transition cursor-pointer ${
                  orderType === 'LIMIT'
                    ? 'bg-sky-500/20 text-sky-300 border border-sky-500/40'
                    : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                Custom Limit Price
              </button>
            </div>
            {idea.entry_range_low != null && idea.entry_range_high != null && (
              <div className="mt-1 flex items-center justify-between text-[10px] text-slate-400 font-mono-num">
                <span>
                  Idea Band: {formatINR(idea.entry_range_low)}–{formatINR(idea.entry_range_high)}
                </span>
                {orderType === 'MARKET' && liveQuote?.source && (
                  <span className="text-emerald-300">
                    {liveQuote.source} • {liveQuote.updated_at_ist}
                  </span>
                )}
              </div>
            )}
          </div>

          {/* Time Machine & Quality Strip */}
          {(idea.time_machine?.available || idea.vol_label) && (
            <div className="rounded-lg border border-[#1E2636] bg-[#0B0E14] px-2.5 py-1.5 text-[11px] flex flex-wrap items-center justify-between gap-2">
              {idea.vol_label && (
                <span className={idea.vol_confirmed ? 'text-emerald-300 font-medium' : 'text-orange-300 font-medium'}>
                  {idea.vol_label}
                </span>
              )}
              {idea.time_machine?.available && (
                <span className="font-mono-num text-slate-300">
                  Win {idea.time_machine.p_target}% | Stop {idea.time_machine.p_stop}% |{' '}
                  <strong
                    className={
                      idea.time_machine.verdict === 'STRONG_EDGE'
                        ? 'text-emerald-300'
                        : idea.time_machine.verdict === 'LOW_ODDS'
                        ? 'text-red-300'
                        : 'text-amber-300'
                    }
                  >
                    {idea.time_machine.verdict_label}
                  </strong>
                </span>
              )}
            </div>
          )}

          {/* Stop Loss Mode Switcher (OR Mid / ATR-14) */}
          {idea.stop_alternatives && (
            <div>
              <div className="flex items-center justify-between mb-1">
                <label className="text-[11px] text-slate-400">
                  Stop Mode {idea.spot_atr14 ? `(ATR14: ₹${idea.spot_atr14})` : ''}
                </label>
                <span className="text-[10px] text-slate-500">1:2 RR auto-updated</span>
              </div>
              <div className="grid grid-cols-3 gap-1.5 rounded-lg border border-[#1E2636] bg-[#0B0E14] p-1">
                {[
                  { key: 'or_mid', label: 'OR Mid' },
                  { key: 'atr14', label: 'ATR-14' },
                  { key: 'or_low', label: isOptions && idea.option_type === 'PE' ? 'OR High' : 'OR Low' },
                ].map((opt) => {
                  const val = idea.stop_alternatives?.[opt.key]
                  const meta = idea.stop_alt_meta?.[opt.key]
                  return (
                    <button
                      key={opt.key}
                      type="button"
                      title={meta?.capped ? `Capped by max-loss: structural SL ₹${meta.desired_stop}, effective spot move ~${meta.effective_spot_move} pts` : undefined}
                      disabled={val == null || meta?.unaffordable === true}
                      onClick={() => applyStopMode(opt.key)}
                      className={`py-1 text-[11px] font-medium rounded-md transition cursor-pointer ${
                        stopMode === opt.key
                          ? 'bg-sky-500/20 text-sky-300 border border-sky-500/40'
                          : 'text-slate-400 hover:text-slate-200 disabled:opacity-40'
                      }`}
                    >
                      {opt.label} {val != null && !meta?.unaffordable ? `(₹${val})` : ''}{meta?.capped ? ' ⚠' : ''}
                    </button>
                  )
                })}
              </div>
              {(() => {
                const m = idea.stop_alt_meta?.[stopMode]
                if (!m) return null
                if (m.unaffordable) {
                  return <p className="mt-1 text-[10px] text-amber-400">This stop mode does not fit your max-loss limit.</p>
                }
                if (m.capped) {
                  return (
                    <p className="mt-1 text-[10px] text-amber-400">
                      Max-loss cap tightened this stop: structural SL ₹{m.desired_stop} → ₹{m.stop}. Spot only has ~{m.effective_spot_move} pts room (structural {m.structural_spot_move} pts).
                    </p>
                  )
                }
                return null
              })()}
            </div>
          )}

          {/* Entry, SL, Target */}
          <div className="grid grid-cols-3 gap-2.5">
            <div>
              <label className="block text-[11px] text-slate-400 mb-1">Entry (₹)</label>
              <input
                type="number"
                step="0.05"
                value={orderType === 'MARKET' ? entryNum : entryPrice}
                disabled={orderType === 'MARKET'}
                onChange={(e) => setEntryPrice(e.target.value)}
                className="w-full rounded-lg border border-[#1E2636] bg-[#0B0E14] px-2.5 py-1.5 text-xs font-mono-num text-slate-100 disabled:opacity-60 focus:border-sky-500 focus:outline-none"
                required
              />
            </div>
            <div>
              <label className="block text-[11px] text-red-400 mb-1">Stop-Loss (₹)</label>
              <input
                type="number"
                step="0.05"
                value={stopLoss}
                onChange={(e) => setStopLoss(e.target.value)}
                className="w-full rounded-lg border border-[#1E2636] bg-[#0B0E14] px-2.5 py-1.5 text-xs font-mono-num text-red-300 focus:border-red-500 focus:outline-none"
                required
              />
            </div>
            <div>
              <label className="block text-[11px] text-emerald-400 mb-1">Target (₹)</label>
              <input
                type="number"
                step="0.05"
                value={targetPrice}
                onChange={(e) => {
                  setRecalcTarget(false)
                  setTargetPrice(e.target.value)
                }}
                className="w-full rounded-lg border border-[#1E2636] bg-[#0B0E14] px-2.5 py-1.5 text-xs font-mono-num text-emerald-300 focus:border-emerald-500 focus:outline-none"
                required
              />
            </div>
          </div>

          {/* Lots / Qty Stepper + Auto-Size Toggle */}
          <div className="flex items-center justify-between rounded-lg border border-[#1E2636] bg-[#0B0E14] px-3 py-2">
            <div>
              <div className="flex items-center gap-2">
                <span className="text-xs font-medium text-slate-200">
                  {isOptions ? 'Number of Lots' : 'Share Quantity'}
                </span>
                {orderType === 'MARKET' && (
                  <button
                    type="button"
                    onClick={() => setAutoSize((v) => !v)}
                    className={`px-1.5 py-0.5 rounded text-[9px] font-semibold border cursor-pointer ${
                      autoSize
                        ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-300'
                        : 'border-slate-600 bg-slate-800 text-slate-300'
                    }`}
                    title="Auto-calculate exact affordable quantity for actual live execution price"
                  >
                    {autoSize ? 'Auto-Size ON' : 'Manual Qty'}
                  </button>
                )}
              </div>
              <div className="text-[11px] font-mono-num text-slate-400">
                {isOptions ? `Total Qty: ${qty} (${lotSize}/lot)` : `Total Qty: ${qty} shares`}
              </div>
            </div>
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                onClick={() => {
                  setAutoSize(false)
                  setLotsOrQty((v) => Math.max(1, Number(v) - 1))
                }}
                className="rounded-md border border-[#1E2636] bg-[#121722] p-1.5 text-slate-300 hover:text-white cursor-pointer"
              >
                <Minus className="h-3.5 w-3.5" />
              </button>
              <input
                type="number"
                min="1"
                value={lotsOrQty}
                onChange={(e) => {
                  setAutoSize(false)
                  setLotsOrQty(Math.max(1, Number(e.target.value) || 1))
                }}
                className="w-16 rounded-md border border-[#1E2636] bg-[#121722] px-2 py-1 text-center text-xs font-mono-num text-slate-100 focus:border-sky-500 focus:outline-none"
              />
              <button
                type="button"
                onClick={() => {
                  setAutoSize(false)
                  setLotsOrQty((v) => Number(v) + 1)
                }}
                className="rounded-md border border-[#1E2636] bg-[#121722] p-1.5 text-slate-300 hover:text-white cursor-pointer"
              >
                <Plus className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>

          {/* Live Cost / Risk Breakdown */}
          <div className="rounded-lg border border-[#1E2636] bg-[#0B0E14] p-3 space-y-1.5 text-xs font-mono-num">
            <div className="flex justify-between">
              <span className="text-slate-400">Capital Required:</span>
              <span className={capExceeded ? 'text-red-400 font-semibold' : 'text-slate-100'}>
                {formatINR(capitalReq)} (Avail {formatINR(availCap)})
              </span>
            </div>
            <div className="flex justify-between">
              <span className="text-slate-400">Est. Charges (at SL / TGT):</span>
              <span className="text-slate-300">{formatINR(chgSL)} / {formatINR(chgTgt)}</span>
            </div>
            <div className="flex justify-between">
              <span className="text-slate-400">Expected Max Loss (Net):</span>
              <span className="text-red-400 font-semibold">-{formatINR(expectedLossNet)}</span>
            </div>
            <div className="flex justify-between">
              <span className="text-slate-400">Expected Profit (Net):</span>
              <span className="text-emerald-400 font-semibold">
                +{formatINR(expectedProfitNet)} (1:{rr})
              </span>
            </div>
            <div className="flex justify-between pt-1 border-t border-[#1E2636]">
              <span className="text-slate-400">Projected Daily Risk:</span>
              <span className={dailyExceeded ? 'text-red-400 font-semibold' : 'text-emerald-400'}>
                {formatINR(dailyProjected)} / {formatINR(maxDaily)}
              </span>
            </div>
          </div>

          {marketClosedOrCutoff && (
            <label className="flex items-start gap-2 rounded-lg border border-amber-500/30 bg-amber-950/30 p-2.5 text-[11px] text-amber-200 cursor-pointer">
              <input
                type="checkbox"
                checked={forceAfterHours}
                onChange={(e) => setForceAfterHours(e.target.checked)}
                className="mt-0.5 accent-amber-400"
              />
              <span>
                {status?.market?.reason || 'Market closed / past cutoff'} — enable <strong>Simulate After-Hours</strong> to place paper trade anyway.
              </span>
            </label>
          )}

          {(dailyExceeded || capExceeded) && (
            <div className="flex items-center gap-2 rounded-lg border border-red-500/40 bg-red-950/40 px-3 py-2 text-[11px] text-red-200">
              <AlertTriangle className="h-4 w-4 shrink-0 text-red-400" />
              <span>
                {dailyExceeded
                  ? 'Projected risk exceeds daily loss limit — reduce lots or tighten stop.'
                  : 'Order value exceeds available capital.'}
              </span>
            </div>
          )}

          {error && (
            <div className="rounded-lg border border-red-500/40 bg-red-950/50 px-3 py-2 text-xs text-red-200">
              {error}
            </div>
          )}

          <div className="flex items-center justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border border-[#1E2636] bg-[#0B0E14] px-3.5 py-2 text-xs font-medium text-slate-300 hover:text-white cursor-pointer"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={submitting || riskPts <= 0}
              className="flex items-center gap-1.5 rounded-lg bg-emerald-500 hover:bg-emerald-400 disabled:opacity-50 px-4 py-2 text-xs font-semibold text-slate-950 transition cursor-pointer"
            >
              <ShieldCheck className="h-3.5 w-3.5" />
              {submitting ? 'Executing...' : 'Execute Paper Trade'}
            </button>
          </div>
        </form>
      </div>
    </div>
  )
}
