import React, { useState } from 'react'
import { Check, CheckCircle2, Eye, FileText, RefreshCw, ShieldCheck, XCircle } from 'lucide-react'
import { formatINR } from '../utils/format'

export default function PositionsLedger({
  pnlData,
  onCloseTrade,
  onSyncLtp,
  onCheckExits,
  onRefreshPnl,
  onSelectTrade,
  monitorLoading,
}) {
  const [tab, setTab] = useState('open')
  const [customExitByKey, setCustomExitByKey] = useState({})

  const openTrades = pnlData?.open_trades || []
  const closedTrades = pnlData?.closed_trades || []
  const logs = pnlData?.logs || []
  const summary = pnlData?.summary || {}

  return (
    <section className="rounded-xl border border-[#1E2636] bg-[#121722] overflow-hidden">
      {/* Ledger Header & Tabs */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#1E2636] px-4 py-2.5">
        <div className="flex items-center gap-1.5">
          <button
            onClick={() => setTab('open')}
            className={`px-3 py-1.5 rounded-lg text-xs font-semibold transition cursor-pointer ${
              tab === 'open'
                ? 'bg-sky-500/20 text-sky-300 border border-sky-500/40'
                : 'text-slate-400 hover:text-slate-200'
            }`}
          >
            Open Positions ({openTrades.length})
          </button>
          <button
            onClick={() => setTab('closed')}
            className={`px-3 py-1.5 rounded-lg text-xs font-semibold transition cursor-pointer ${
              tab === 'closed'
                ? 'bg-sky-500/20 text-sky-300 border border-sky-500/40'
                : 'text-slate-400 hover:text-slate-200'
            }`}
          >
            Closed Trades ({closedTrades.length})
          </button>
          <button
            onClick={() => setTab('logs')}
            className={`px-3 py-1.5 rounded-lg text-xs font-semibold transition flex items-center gap-1 cursor-pointer ${
              tab === 'logs'
                ? 'bg-sky-500/20 text-sky-300 border border-sky-500/40'
                : 'text-slate-400 hover:text-slate-200'
            }`}
          >
            <FileText className="h-3.5 w-3.5" />
            Monitor Log
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-4 text-xs font-mono-num">
          <div className="text-slate-400">
            Unrealized:{' '}
            <span className={summary.unrealized_net_pnl >= 0 ? 'text-emerald-400 font-semibold' : 'text-red-400 font-semibold'}>
              {formatINR(summary.unrealized_net_pnl ?? 0, true)}
            </span>
          </div>
          <div className="text-slate-400">
            Realized Net:{' '}
            <span className={summary.realized_net_pnl >= 0 ? 'text-emerald-400 font-semibold' : 'text-red-400 font-semibold'}>
              {formatINR(summary.realized_net_pnl ?? 0, true)}
            </span>
          </div>
          <div className="text-slate-400">
            Win Rate: <span className="text-slate-200 font-semibold">{summary.win_rate ?? 0}%</span>
          </div>

          <div className="flex items-center gap-1.5">
            <button
              onClick={onCheckExits}
              disabled={monitorLoading}
              className="flex items-center gap-1 rounded-lg border border-amber-500/40 bg-amber-500/15 hover:bg-amber-500/25 px-2.5 py-1 text-xs font-semibold text-amber-300 transition cursor-pointer"
            >
              <ShieldCheck className="h-3.5 w-3.5" />
              {monitorLoading ? 'Checking...' : 'Check Exits Now'}
            </button>
            <button
              onClick={onRefreshPnl}
              className="rounded-lg border border-[#1E2636] bg-[#0B0E14] p-1.5 text-slate-300 hover:text-white transition cursor-pointer"
              title="Refresh P&L"
            >
              <RefreshCw className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
      </div>

      {/* Tab Content */}
      <div className="overflow-x-auto max-h-64 overflow-y-auto">
        {tab === 'open' && (
          <table className="w-full text-left text-xs">
            <thead className="border-b border-[#1E2636] bg-[#0B0E14]/60 text-[10px] uppercase tracking-wider text-slate-400">
              <tr>
                <th className="px-4 py-2">ID / Contract</th>
                <th className="px-3 py-2">Mode</th>
                <th className="px-3 py-2 text-right">Qty</th>
                <th className="px-3 py-2 text-right">Entry</th>
                <th className="px-3 py-2 text-right">Current Price</th>
                <th className="px-3 py-2 text-right">Stop Loss</th>
                <th className="px-3 py-2 text-right">Target</th>
                <th className="px-3 py-2 text-right">Unrl Net P&L</th>
                <th className="px-4 py-2 text-right">Sync LTP / Close</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[#1E2636]/70 font-mono-num">
              {openTrades.length === 0 ? (
                <tr>
                  <td colSpan={9} className="px-4 py-6 text-center text-slate-500 font-sans">
                    No open paper trades. Select an idea on the right to execute a paper trade.
                  </td>
                </tr>
              ) : (
                openTrades.map((t) => {
                  const key = `${t.mode}-${t.id}`
                  const customPx = customExitByKey[key] ?? ''
                  return (
                    <tr
                      key={key}
                      onClick={() => onSelectTrade && onSelectTrade(t)}
                      className="hover:bg-[#0B0E14]/60 cursor-pointer transition"
                      title="Click to inspect full Idea vs Actual Trade Details"
                    >
                      <td className="px-4 py-2 font-sans">
                        <div className="font-semibold text-slate-100 flex items-center gap-1.5">
                          <span>#{t.id} {t.contract}</span>
                          <Eye className="h-3 w-3 text-slate-500" />
                        </div>
                        <div className="text-[10px] text-slate-500">
                          {t.opened_at}
                          {t.slippage_per_unit != null && (
                            <span className="ml-1.5 text-slate-400">
                              • Fill vs Idea {t.slippage_per_unit >= 0 ? '+' : ''}₹{t.slippage_per_unit}
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="px-3 py-2 uppercase text-[10px] text-sky-300">{t.mode}</td>
                      <td className="px-3 py-2 text-right text-slate-200">
                        {t.mode === 'options' ? `${t.lots}L (${t.qty})` : t.qty}
                      </td>
                      <td className="px-3 py-2 text-right text-slate-200">{formatINR(t.entry_price)}</td>
                      <td className="px-3 py-2 text-right">
                        <div className={t.is_estimated ? 'text-amber-300 font-semibold' : 'text-sky-300 font-semibold'}>
                          {formatINR(t.live_price)}
                        </div>
                        <div className="text-[9px] font-sans">
                          <span
                            title={t.price_source_detail}
                            className={`px-1 py-0.5 rounded ${
                              t.is_estimated
                                ? 'bg-amber-500/15 text-amber-300'
                                : 'bg-emerald-500/15 text-emerald-300'
                            }`}
                          >
                            {t.price_source}
                          </span>
                        </div>
                      </td>
                      <td className="px-3 py-2 text-right text-red-400">{formatINR(t.stop_loss)}</td>
                      <td className="px-3 py-2 text-right text-emerald-400">{formatINR(t.target_price)}</td>
                      <td
                        className={`px-3 py-2 text-right font-semibold ${
                          t.unrealized_net_pnl >= 0 ? 'text-emerald-400' : 'text-red-400'
                        }`}
                      >
                        {formatINR(t.unrealized_net_pnl, true)}
                      </td>
                      <td className="px-4 py-2 text-right" onClick={(e) => e.stopPropagation()}>
                        <div className="inline-flex items-center gap-1.5">
                          <button
                            type="button"
                            onClick={() => onSelectTrade && onSelectTrade(t)}
                            title="View Full Trade Comparison"
                            className="inline-flex items-center gap-1 rounded border border-[#1E2636] bg-[#0B0E14] hover:border-sky-500/50 px-2 py-1 text-[11px] font-sans text-slate-300 hover:text-sky-300 transition cursor-pointer"
                          >
                            <Eye className="h-3 w-3" />
                            Details
                          </button>
                          <input
                            type="number"
                            step="0.05"
                            placeholder="Real LTP"
                            value={customPx}
                            onChange={(e) =>
                              setCustomExitByKey((prev) => ({ ...prev, [key]: e.target.value }))
                            }
                            className="w-20 rounded border border-[#1E2636] bg-[#0B0E14] px-1.5 py-1 text-[11px] text-slate-200 focus:border-sky-500 focus:outline-none"
                          />
                          {t.mode === 'options' && (
                            <button
                              type="button"
                              disabled={!customPx || Number(customPx) <= 0}
                              onClick={() => {
                                onSyncLtp({
                                  trade_id: t.id,
                                  strike: t.strike,
                                  option_type: t.option_type,
                                  expiry: t.expiry,
                                  ltp: Number(customPx),
                                })
                                setCustomExitByKey((prev) => ({ ...prev, [key]: '' }))
                              }}
                              className="inline-flex items-center gap-0.5 rounded bg-sky-500/20 hover:bg-sky-500/35 disabled:opacity-40 border border-sky-500/40 px-2 py-1 text-[11px] font-sans font-semibold text-sky-300 transition cursor-pointer"
                            >
                              <Check className="h-3 w-3" />
                              Sync
                            </button>
                          )}
                          <button
                            onClick={() =>
                              onCloseTrade(t.id, t.mode, customPx ? Number(customPx) : null)
                            }
                            className="rounded bg-red-500/20 hover:bg-red-500/35 border border-red-500/40 px-2.5 py-1 text-[11px] font-sans font-semibold text-red-300 transition cursor-pointer"
                          >
                            Close
                          </button>
                        </div>
                      </td>
                    </tr>
                  )
                })
              )}
            </tbody>
          </table>
        )}

        {tab === 'closed' && (
          <table className="w-full text-left text-xs">
            <thead className="border-b border-[#1E2636] bg-[#0B0E14]/60 text-[10px] uppercase tracking-wider text-slate-400">
              <tr>
                <th className="px-4 py-2">ID / Contract</th>
                <th className="px-3 py-2">Reason</th>
                <th className="px-3 py-2 text-right">Qty</th>
                <th className="px-3 py-2 text-right">Entry</th>
                <th className="px-3 py-2 text-right">Exit</th>
                <th className="px-3 py-2 text-right">Gross P&L</th>
                <th className="px-3 py-2 text-right">Charges</th>
                <th className="px-4 py-2 text-right">Net P&L</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[#1E2636]/70 font-mono-num">
              {closedTrades.length === 0 ? (
                <tr>
                  <td colSpan={8} className="px-4 py-6 text-center text-slate-500 font-sans">
                    No closed paper trades yet.
                  </td>
                </tr>
              ) : (
                closedTrades.map((t) => (
                  <tr
                    key={`${t.mode}-${t.id}`}
                    onClick={() => onSelectTrade && onSelectTrade(t)}
                    className="hover:bg-[#0B0E14]/60 cursor-pointer transition"
                    title="Click to inspect full Idea vs Actual Trade Details"
                  >
                    <td className="px-4 py-2 font-sans">
                      <div className="font-semibold text-slate-100 flex items-center gap-1.5">
                        <span>#{t.id} {t.contract}</span>
                        <Eye className="h-3 w-3 text-slate-500" />
                      </div>
                      <div className="text-[10px] text-slate-500">{t.closed_at}</div>
                    </td>
                    <td className="px-3 py-2">
                      <span className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] bg-slate-800 text-slate-300">
                        {Number(t.net_pnl) >= 0 ? (
                          <CheckCircle2 className="h-3 w-3 text-emerald-400" />
                        ) : (
                          <XCircle className="h-3 w-3 text-red-400" />
                        )}
                        {t.exit_reason}
                      </span>
                    </td>
                    <td className="px-3 py-2 text-right text-slate-200">{t.qty}</td>
                    <td className="px-3 py-2 text-right text-slate-200">{formatINR(t.entry_price)}</td>
                    <td className="px-3 py-2 text-right text-slate-200">{formatINR(t.exit_price)}</td>
                    <td className="px-3 py-2 text-right text-slate-300">{formatINR(t.gross_pnl, true)}</td>
                    <td className="px-3 py-2 text-right text-amber-300">{formatINR(t.total_charges)}</td>
                    <td
                      className={`px-4 py-2 text-right font-semibold ${
                        t.net_pnl >= 0 ? 'text-emerald-400' : 'text-red-400'
                      }`}
                    >
                      {formatINR(t.net_pnl, true)}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        )}

        {tab === 'logs' && (
          <div className="p-3 space-y-1 font-mono-num text-[11px] bg-[#0B0E14]">
            {logs.length === 0 ? (
              <div className="text-slate-500 py-4 text-center font-sans">No log entries yet.</div>
            ) : (
              logs.map((line, i) => (
                <div key={i} className="text-slate-300 border-b border-[#1E2636]/40 pb-1">
                  {line}
                </div>
              ))
            )}
          </div>
        )}
      </div>
    </section>
  )
}
