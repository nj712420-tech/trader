import React from 'react'
import { ArrowRight, CheckCircle2, Clock, Layers, TrendingDown, TrendingUp, X, XCircle } from 'lucide-react'
import { formatINR, formatNum } from '../utils/format'

export default function TradeDetailModal({ trade, onClose, onCloseTrade }) {
  if (!trade) return null

  const isOpen = trade.exit_price == null
  const isOptions = trade.mode === 'options'
  const hasIdea = trade.idea_entry_mid != null || trade.idea_entry_low != null

  const actualFill = Number(trade.entry_price || 0)
  const ideaMid = trade.idea_entry_mid != null ? Number(trade.idea_entry_mid) : null
  const slipU = trade.slippage_per_unit != null ? Number(trade.slippage_per_unit) : (ideaMid != null ? actualFill - ideaMid : null)
  const slipTot = trade.slippage_total_inr != null ? Number(trade.slippage_total_inr) : (slipU != null ? slipU * Number(trade.qty || 0) : null)

  const liveOrExitPx = isOpen ? trade.live_price : trade.exit_price
  const currentNetPnl = isOpen ? Number(trade.unrealized_net_pnl || 0) : Number(trade.net_pnl || 0)
  const currentGrossPnl = isOpen ? Number(trade.unrealized_gross_pnl || 0) : Number(trade.gross_pnl || 0)
  const chargesShown = isOpen ? Number(trade.live_est_charges || trade.buy_charges || 0) : Number(trade.total_charges || 0)

  const targetDiffVsIdea =
    trade.idea_expected_profit != null && trade.actual_expected_profit != null
      ? Number(trade.actual_expected_profit) - Number(trade.idea_expected_profit)
      : null
  const liveDiffVsIdea =
    trade.idea_expected_profit != null ? currentNetPnl - Number(trade.idea_expected_profit) : null

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 backdrop-blur-sm p-4"
      onClick={onClose}
    >
      <div
        className="w-full max-w-3xl rounded-xl border border-[#1E2636] bg-[#121722] shadow-2xl overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="flex items-center justify-between border-b border-[#1E2636] px-4 py-3 bg-[#0B0E14]/70">
          <div>
            <div className="flex items-center gap-2 flex-wrap">
              <span
                className={`px-2 py-0.5 rounded text-[10px] font-bold uppercase border ${
                  isOpen
                    ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-300'
                    : 'border-slate-600 bg-slate-800 text-slate-300'
                }`}
              >
                {isOpen ? 'OPEN POSITION' : `CLOSED · ${trade.exit_reason || 'DONE'}`}
              </span>
              <span className="text-[11px] font-mono-num text-sky-400">
                #{trade.id} • {isOptions ? 'Nifty Options' : 'NSE Equity'}
              </span>
              {trade.fill_source && (
                <span className="px-1.5 py-0.5 rounded text-[9px] font-semibold border border-sky-500/35 bg-sky-500/10 text-sky-300">
                  Fill: {trade.fill_source}
                </span>
              )}
              {trade.stop_mode && (
                <span className="px-1.5 py-0.5 rounded text-[9px] font-semibold uppercase border border-slate-700 bg-[#121722] text-slate-300">
                  SL: {trade.stop_mode}
                </span>
              )}
            </div>
            <h3 className="text-base font-semibold text-slate-100 mt-1">{trade.contract}</h3>
          </div>
          <button
            onClick={onClose}
            className="rounded-lg p-1.5 text-slate-400 hover:bg-[#1E2636] hover:text-slate-100 transition cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="p-4 space-y-4">
          {/* 3-Column Comparison: Algo Idea -> Actual Fill -> Current Live / Exit */}
          <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
            {/* Column 1: Idea Time Snapshot */}
            <div className="rounded-lg border border-[#1E2636] bg-[#0B0E14] p-3 space-y-2">
              <div className="flex items-center justify-between border-b border-[#1E2636] pb-1.5">
                <span className="text-[11px] font-semibold uppercase tracking-wider text-amber-300">
                  1. Algo Idea Plan
                </span>
                {trade.idea_source && (
                  <span className="text-[9px] text-slate-400 font-mono-num">{trade.idea_source}</span>
                )}
              </div>
              {hasIdea ? (
                <div className="space-y-1.5 text-xs font-mono-num">
                  <div className="flex justify-between">
                    <span className="text-slate-400 font-sans">Idea Range:</span>
                    <span className="text-slate-100 font-semibold">
                      {trade.idea_entry_low != null && trade.idea_entry_high != null
                        ? `${formatINR(trade.idea_entry_low)} – ${formatINR(trade.idea_entry_high)}`
                        : formatINR(ideaMid)}
                    </span>
                  </div>
                  <div className="flex justify-between">
                    <span className="text-slate-400 font-sans">Idea Ref Price:</span>
                    <span className="text-slate-200">{formatINR(ideaMid)}</span>
                  </div>
                  <div className="flex justify-between">
                    <span className="text-slate-400 font-sans">Suggested Qty:</span>
                    <span className="text-slate-200">{trade.idea_qty ?? trade.qty}</span>
                  </div>
                  <div className="flex justify-between">
                    <span className="text-slate-400 font-sans">Idea SL / TGT:</span>
                    <span className="text-slate-300">
                      {trade.idea_stop_price != null ? formatINR(trade.idea_stop_price) : '-'} /{' '}
                      {trade.idea_target_price != null ? formatINR(trade.idea_target_price) : '-'}
                    </span>
                  </div>
                  <div className="flex justify-between pt-1.5 border-t border-[#1E2636]">
                    <span className="text-slate-400 font-sans">Idea Target Profit:</span>
                    <span className="text-emerald-400 font-semibold">
                      {trade.idea_expected_profit != null ? formatINR(trade.idea_expected_profit, true) : 'N/A'}
                    </span>
                  </div>
                </div>
              ) : (
                <div className="text-xs text-slate-500 py-4 leading-relaxed">
                  Executed before Idea Snapshot tracking was enabled (CLI / legacy trade).
                </div>
              )}
            </div>

            {/* Column 2: Actual Execution Fill */}
            <div className="rounded-lg border border-sky-500/35 bg-[#0B0E14] p-3 space-y-2">
              <div className="flex items-center justify-between border-b border-[#1E2636] pb-1.5">
                <span className="text-[11px] font-semibold uppercase tracking-wider text-sky-300">
                  2. Actual Trade Fill
                </span>
                <span className="text-[10px] text-slate-400 flex items-center gap-1">
                  <Layers className="h-3 w-3" />
                  {isOptions ? `${trade.lots}L (${trade.qty})` : `${trade.qty} sh`}
                </span>
              </div>
              <div className="space-y-1.5 text-xs font-mono-num">
                <div className="flex justify-between">
                  <span className="text-slate-400 font-sans">Actual Buy Price:</span>
                  <span className="text-sky-300 font-bold">{formatINR(actualFill)}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-slate-400 font-sans">Slippage vs Idea:</span>
                  {slipU != null ? (
                    <span className={slipU <= 0 ? 'text-emerald-400' : 'text-amber-300'}>
                      {slipU >= 0 ? '+' : ''}{formatNum(slipU)}/u ({slipTot >= 0 ? '+' : ''}{formatINR(slipTot)})
                    </span>
                  ) : (
                    <span className="text-slate-500">—</span>
                  )}
                </div>
                <div className="flex justify-between">
                  <span className="text-slate-400 font-sans">Executed Qty:</span>
                  <span className="text-slate-100 font-semibold">{trade.qty}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-slate-400 font-sans">Capital Deployed:</span>
                  <span className="text-slate-200">{formatINR(trade.capital_deployed || actualFill * trade.qty)}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-slate-400 font-sans">Actual SL / TGT:</span>
                  <span>
                    <span className="text-red-400">{formatINR(trade.stop_loss)}</span> /{' '}
                    <span className="text-emerald-400">{formatINR(trade.target_price)}</span>
                  </span>
                </div>
                <div className="flex justify-between pt-1.5 border-t border-[#1E2636]">
                  <span className="text-slate-400 font-sans">Target Profit (Fill):</span>
                  <span className="text-emerald-400 font-semibold">
                    {formatINR(trade.actual_expected_profit, true)}
                  </span>
                </div>
              </div>
            </div>

            {/* Column 3: Live P&L / Closed Outcome */}
            <div
              className={`rounded-lg border p-3 space-y-2 bg-[#0B0E14] ${
                currentNetPnl >= 0 ? 'border-emerald-500/35' : 'border-red-500/35'
              }`}
            >
              <div className="flex items-center justify-between border-b border-[#1E2636] pb-1.5">
                <span className="text-[11px] font-semibold uppercase tracking-wider text-emerald-300">
                  3. {isOpen ? 'Live Position P&L' : 'Final Exit Result'}
                </span>
                {currentNetPnl >= 0 ? (
                  <TrendingUp className="h-3.5 w-3.5 text-emerald-400" />
                ) : (
                  <TrendingDown className="h-3.5 w-3.5 text-red-400" />
                )}
              </div>
              <div className="space-y-1.5 text-xs font-mono-num">
                <div className="flex justify-between">
                  <span className="text-slate-400 font-sans">{isOpen ? 'Current Live LTP:' : 'Exit Price:'}</span>
                  <span className="text-slate-100 font-bold">
                    {liveOrExitPx != null ? formatINR(liveOrExitPx) : '—'}
                  </span>
                </div>
                {isOpen && (
                  <div className="flex justify-between">
                    <span className="text-slate-400 font-sans">Feed Source:</span>
                    <span className={trade.is_estimated ? 'text-amber-300' : 'text-emerald-300'}>
                      {trade.price_source}
                    </span>
                  </div>
                )}
                <div className="flex justify-between">
                  <span className="text-slate-400 font-sans">Gross P&amp;L:</span>
                  <span className={currentGrossPnl >= 0 ? 'text-emerald-300' : 'text-red-300'}>
                    {formatINR(currentGrossPnl, true)}
                  </span>
                </div>
                <div className="flex justify-between">
                  <span className="text-slate-400 font-sans">Est. Charges/Taxes:</span>
                  <span className="text-amber-300">-{formatINR(chargesShown)}</span>
                </div>
                <div className="flex justify-between pt-1.5 border-t border-[#1E2636]">
                  <span className="text-slate-300 font-sans font-semibold">
                    {isOpen ? 'Current Net P&L:' : 'Realized Net P&L:'}
                  </span>
                  <span className={`font-bold text-sm ${currentNetPnl >= 0 ? 'text-emerald-400' : 'text-red-400'}`}>
                    {formatINR(currentNetPnl, true)}
                  </span>
                </div>
                {targetDiffVsIdea != null && (
                  <div className="flex justify-between text-[11px]">
                    <span className="text-slate-500 font-sans">Fill TGT vs Idea TGT:</span>
                    <span className={targetDiffVsIdea >= 0 ? 'text-emerald-300' : 'text-amber-300'}>
                      {formatINR(targetDiffVsIdea, true)}
                    </span>
                  </div>
                )}
              </div>
            </div>
          </div>

          {/* Spot / Audit Footer Strip */}
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[#1E2636] bg-[#0B0E14]/80 px-3 py-2 text-[11px] text-slate-400">
            <div className="flex flex-wrap items-center gap-3 font-mono-num">
              <span className="flex items-center gap-1">
                <Clock className="h-3 w-3 text-slate-500" />
                Opened: {trade.opened_at}
              </span>
              {!isOpen && trade.closed_at && <span>Closed: {trade.closed_at}</span>}
              {trade.spot_at_entry != null && isOptions && (
                <span>
                  Spot Entry {formatNum(trade.spot_at_entry)}
                  {isOpen && trade.spot_live != null ? ` → Live ${formatNum(trade.spot_live)}` : ''}
                </span>
              )}
              {liveDiffVsIdea != null && (
                <span>
                  Vs Idea Goal:{' '}
                  <strong className={liveDiffVsIdea >= 0 ? 'text-emerald-300' : 'text-slate-300'}>
                    {formatINR(liveDiffVsIdea, true)}
                  </strong>
                </span>
              )}
            </div>
            {trade.notes && <span className="text-slate-500 truncate max-w-xs">{trade.notes}</span>}
          </div>

          {/* Actions */}
          <div className="flex items-center justify-end gap-2">
            {isOpen && onCloseTrade && (
              <button
                type="button"
                onClick={() => {
                  onCloseTrade(trade.id, trade.mode, null)
                  onClose()
                }}
                className="rounded-lg border border-red-500/40 bg-red-500/20 hover:bg-red-500/30 px-3.5 py-1.5 text-xs font-semibold text-red-300 transition cursor-pointer"
              >
                Square-Off Now at Live LTP
              </button>
            )}
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border border-[#1E2636] bg-[#0B0E14] hover:bg-[#1E2636] px-4 py-1.5 text-xs font-medium text-slate-200 transition cursor-pointer"
            >
              Close Modal
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}
