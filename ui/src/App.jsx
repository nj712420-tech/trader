import React, { useCallback, useEffect, useRef, useState } from 'react'
import HeaderBar from './components/HeaderBar'
import TradingChart from './components/TradingChart'
import TradeIdeasPanel from './components/TradeIdeasPanel'
import OrderTicketModal from './components/OrderTicketModal'
import PositionsLedger from './components/PositionsLedger'
import TradeDetailModal from './components/TradeDetailModal'

async function fetchJSON(url, opts) {
  const res = await fetch(url, opts)
  const data = await res.json().catch(() => ({}))
  if (!res.ok) {
    throw new Error(data.detail || `Request failed (${res.status})`)
  }
  return data
}

export default function App() {
  const [status, setStatus] = useState(null)
  const [mode, setMode] = useState('options')
  const [strikeMode, setStrikeMode] = useState('atm')
  const [symbol, setSymbol] = useState('^NSEI')
  const [interval, setIntervalVal] = useState('5m')
  const [range, setRange] = useState('1d')

  const [chartData, setChartData] = useState(null)
  const [chartLoading, setChartLoading] = useState(false)
  const [chartError, setChartError] = useState(null)

  const [liveTick, setLiveTick] = useState(null)
  const [lastTickMs, setLastTickMs] = useState(null)
  const [lastTickIst, setLastTickIst] = useState('')
  const [livePolling, setLivePolling] = useState(true)
  const tickInFlightRef = useRef(false)

  const [ideasData, setIdeasData] = useState(null)
  const [ideasLoading, setIdeasLoading] = useState(false)
  const [ideasError, setIdeasError] = useState(null)

  const [pnlData, setPnlData] = useState(null)
  const [monitorLoading, setMonitorLoading] = useState(false)

  const [refreshMinutes, setRefreshMinutes] = useState(5)
  const [autoRefresh, setAutoRefresh] = useState(true)
  const [countdownSec, setCountdownSec] = useState(300)

  const [selectedIdea, setSelectedIdea] = useState(null)
  const [selectedTradeRef, setSelectedTradeRef] = useState(null)
  const [ticketSubmitting, setTicketSubmitting] = useState(false)
  const [ticketError, setTicketError] = useState(null)
  const [toast, setToast] = useState(null)

  const showToast = useCallback((msg, tone = 'info') => {
    setToast({ msg, tone })
    window.setTimeout(() => setToast(null), 5000)
  }, [])

  const loadStatus = useCallback(async () => {
    try {
      const data = await fetchJSON('/api/status')
      setStatus(data)
    } catch (err) {
      console.error('Status error:', err)
    }
  }, [])

  const loadChart = useCallback(async () => {
    setChartLoading(true)
    setChartError(null)
    try {
      const q = new URLSearchParams({ symbol, interval, range }).toString()
      const data = await fetchJSON(`/api/chart?${q}`)
      setChartData(data)
      if (data.updated_epoch_ms) {
        setLastTickMs(data.updated_epoch_ms)
        setLastTickIst(data.updated_at_ist || '')
      }
    } catch (err) {
      setChartError(err.message)
    } finally {
      setChartLoading(false)
    }
  }, [symbol, interval, range])

  const loadIdeas = useCallback(
    async (forceRefresh = false) => {
      setIdeasLoading(true)
      setIdeasError(null)
      try {
        const q = new URLSearchParams({
          mode,
          strike_mode: strikeMode,
          refresh: forceRefresh ? '1' : '0',
        }).toString()
        const data = await fetchJSON(`/api/ideas?${q}`)
        setIdeasData(data)
      } catch (err) {
        setIdeasError(err.message)
      } finally {
        setIdeasLoading(false)
      }
    },
    [mode, strikeMode]
  )

  const loadPnl = useCallback(async () => {
    try {
      const data = await fetchJSON('/api/pnl')
      setPnlData(data)
    } catch (err) {
      console.error('PnL error:', err)
    }
  }, [])

  const runLiveTick = useCallback(async () => {
    if (tickInFlightRef.current) return
    tickInFlightRef.current = true
    try {
      const q = new URLSearchParams({ symbol, interval, auto_exit: '1' }).toString()
      const data = await fetchJSON(`/api/live-tick?${q}`)
      setLiveTick(data)
      setLastTickMs(data.updated_epoch_ms || Date.now())
      setLastTickIst(data.updated_at_ist || '')
      setPnlData(data.pnl)
      setStatus((prev) =>
        prev
          ? {
              ...prev,
              market: data.market,
              risk: data.risk,
              data_source: data.data_source ?? prev.data_source,
              connected: data.connected ?? prev.connected,
              last_tick_ist: data.last_tick_ist ?? prev.last_tick_ist,
              angel_feed: data.angel_feed ?? prev.angel_feed,
            }
          : {
              market: data.market,
              risk: data.risk,
              config: {},
              data_source: data.data_source,
              connected: data.connected,
              last_tick_ist: data.last_tick_ist,
              angel_feed: data.angel_feed,
            }
      )
      if (data.newly_closed && data.newly_closed.length > 0) {
        const first = data.newly_closed[0]
        showToast(
          `Exit triggered (${first.reason}): #${first.id} ${first.contract || first.symbol} • Net ${
            first.net_pnl >= 0 ? '+' : ''
          }₹${first.net_pnl}`,
          first.net_pnl >= 0 ? 'success' : 'warn'
        )
      }
    } catch (err) {
      console.error('Live tick error:', err)
    } finally {
      tickInFlightRef.current = false
    }
  }, [symbol, interval, showToast])

  const refreshAll = useCallback(
    async (forceIdeas = false) => {
      await Promise.all([loadStatus(), loadChart(), loadIdeas(forceIdeas), loadPnl()])
      setCountdownSec(refreshMinutes * 60)
    },
    [loadStatus, loadChart, loadIdeas, loadPnl, refreshMinutes]
  )

  useEffect(() => {
    loadStatus()
    loadPnl()
  }, [loadStatus, loadPnl])

  useEffect(() => {
    setLiveTick(null)
    loadChart()
  }, [loadChart])

  useEffect(() => {
    loadIdeas(false)
  }, [loadIdeas])

  // Fast 2-second real-time polling decoupled from Trade Ideas timer
  const marketOpen = Boolean(status?.market?.open)
  const angelConnected = Boolean(status?.connected || status?.data_source === 'ANGEL_SMARTAPI_LIVE')
  const openCount = Number(pnlData?.summary?.open_count || 0)

  useEffect(() => {
    if (!livePolling) return undefined
    const pollMs = angelConnected || marketOpen || openCount > 0 ? 2000 : 10000
    const id = window.setInterval(() => {
      runLiveTick()
    }, pollMs)
    return () => window.clearInterval(id)
  }, [livePolling, angelConnected, marketOpen, openCount, runLiveTick])

  // Trade Ideas slow background refresh timer (2m / 5m / 10m)
  useEffect(() => {
    setCountdownSec(refreshMinutes * 60)
  }, [refreshMinutes])

  useEffect(() => {
    if (!autoRefresh) return undefined
    const id = window.setInterval(() => {
      setCountdownSec((prev) => {
        if (prev <= 1) {
          loadIdeas(true)
          return refreshMinutes * 60
        }
        return prev - 1
      })
    }, 1000)
    return () => window.clearInterval(id)
  }, [autoRefresh, refreshMinutes, loadIdeas])

  const handleModeChange = (nextMode) => {
    setMode(nextMode)
    if (nextMode === 'options') {
      setSymbol('^NSEI')
    } else if (symbol === '^NSEI' || symbol === '^NSEBANK') {
      setSymbol('RELIANCE.NS')
    }
  }

  const handleSyncLtp = async (payload) => {
    try {
      const res = await fetchJSON('/api/ltp/sync', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...payload, source: payload?.source || 'MANUAL_LTP' }),
      })
      showToast(
        `Synced LIVE LTP: ${res.strike} ${res.option_type} = ₹${res.ltp}`,
        'success'
      )
      await Promise.all([runLiveTick(), loadIdeas(true)])
      if (selectedIdea && selectedIdea.strike === res.strike && selectedIdea.option_type === res.option_type) {
        setSelectedIdea((prev) => (prev ? { ...prev, entry_price: res.ltp, source: res.source, is_estimated: false } : prev))
      }
    } catch (err) {
      showToast(err.message, 'error')
    }
  }

  const handleClearLtp = async (strike, optionType, expiry) => {
    try {
      const q = new URLSearchParams({
        strike: String(strike),
        option_type: optionType,
        expiry: expiry || '',
      }).toString()
      await fetchJSON(`/api/option-ltp?${q}`, { method: 'DELETE' })
      showToast(`Cleared synced LTP for ${strike} ${optionType} (using automatic feed)`, 'info')
      await Promise.all([runLiveTick(), loadIdeas(true)])
    } catch (err) {
      showToast(err.message, 'error')
    }
  }

  const handleExecuteTrade = async (payload) => {
    setTicketSubmitting(true)
    setTicketError(null)
    try {
      const res = await fetchJSON('/api/trade/execute', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      setSelectedIdea(null)
      const slipTxt =
        res.slippage_per_unit != null
          ? ` • vs Idea ${res.slippage_per_unit >= 0 ? '+' : ''}₹${res.slippage_per_unit}`
          : ''
      showToast(
        `Filled #${res.id}: ${res.qty} ${res.contract} @ ₹${res.entry_price} (${res.price_source || 'LIVE'})${slipTxt}`,
        'success'
      )
      await Promise.all([runLiveTick(), loadChart()])
    } catch (err) {
      setTicketError(err.message)
    } finally {
      setTicketSubmitting(false)
    }
  }

  const handleCloseTrade = async (id, tradeMode, exitPrice = null) => {
    try {
      const res = await fetchJSON('/api/trade/close', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id, mode: tradeMode, exit_price: exitPrice, reason: 'MANUAL' }),
      })
      showToast(
        `Closed #${res.id} (${res.contract || res.symbol}) • Net ${res.net_pnl >= 0 ? '+' : ''}₹${res.net_pnl}`,
        res.net_pnl >= 0 ? 'success' : 'warn'
      )
      await Promise.all([runLiveTick(), loadChart()])
    } catch (err) {
      showToast(err.message, 'error')
    }
  }

  const handleCheckExits = async () => {
    setMonitorLoading(true)
    try {
      const res = await fetchJSON('/api/monitor/check', { method: 'POST' })
      if (res.closed_trades?.length > 0) {
        showToast(`Exit monitor triggered ${res.closed_trades.length} close(s).`, 'warn')
      } else {
        showToast(`Exits checked (${res.open_count} open) — no triggers hit.`, 'info')
      }
      await Promise.all([runLiveTick(), loadChart()])
    } catch (err) {
      showToast(err.message, 'error')
    } finally {
      setMonitorLoading(false)
    }
  }

  return (
    <div className="min-h-screen flex flex-col bg-[#0B0E14] text-slate-100">
      <HeaderBar
        status={status}
        mode={mode}
        onModeChange={handleModeChange}
        refreshMinutes={refreshMinutes}
        onRefreshMinutesChange={setRefreshMinutes}
        autoRefresh={autoRefresh}
        onToggleAutoRefresh={() => setAutoRefresh((v) => !v)}
        countdownSec={countdownSec}
        onInsightClick={() => refreshAll(true)}
        insightLoading={ideasLoading || chartLoading}
        lastTickMs={lastTickMs}
        lastTickIst={lastTickIst}
        livePolling={livePolling}
        onToggleLivePolling={() => setLivePolling((v) => !v)}
      />

      {toast && (
        <div
          className={`fixed bottom-4 right-4 z-50 rounded-lg border px-4 py-2.5 text-xs font-medium shadow-xl ${
            toast.tone === 'success'
              ? 'border-emerald-500/40 bg-emerald-950/90 text-emerald-200'
              : toast.tone === 'error'
              ? 'border-red-500/40 bg-red-950/90 text-red-200'
              : 'border-sky-500/40 bg-slate-900/95 text-sky-200'
          }`}
        >
          {toast.msg}
        </div>
      )}

      <main className="flex-1 flex flex-col gap-3 p-3 max-w-[1800px] w-full mx-auto">
        {/* Main Split: 70% Chart + 30% Trade Ideas */}
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-3 flex-1 min-h-[520px]">
          <div className="lg:col-span-8 xl:col-span-9 min-h-[500px]">
            <TradingChart
              symbol={symbol}
              onSymbolChange={setSymbol}
              interval={interval}
              onIntervalChange={setIntervalVal}
              range={range}
              onRangeChange={setRange}
              chartData={chartData}
              liveTick={liveTick}
              lastTickMs={lastTickMs}
              loading={chartLoading}
              error={chartError}
              onQuickClose={(t) => handleCloseTrade(t.id, t.mode, null)}
              onSyncLtp={handleSyncLtp}
            />
          </div>

          <div className="lg:col-span-4 xl:col-span-3 min-h-[500px]">
            <TradeIdeasPanel
              mode={mode}
              strikeMode={strikeMode}
              onStrikeModeChange={setStrikeMode}
              ideasData={ideasData}
              loading={ideasLoading}
              error={ideasError}
              onSelectIdea={(idea) => {
                setTicketError(null)
                setSelectedIdea(idea)
              }}
              onSelectSymbolForChart={(sym) => setSymbol(sym)}
              onSyncLtp={handleSyncLtp}
              onClearLtp={handleClearLtp}
            />
          </div>
        </div>

        {/* Bottom Docked Positions & P&L Ledger */}
        <PositionsLedger
          pnlData={pnlData}
          onCloseTrade={handleCloseTrade}
          onSyncLtp={handleSyncLtp}
          onCheckExits={handleCheckExits}
          onRefreshPnl={() => runLiveTick()}
          onSelectTrade={(t) => setSelectedTradeRef({ id: t.id, mode: t.mode })}
          monitorLoading={monitorLoading}
        />
      </main>

      <OrderTicketModal
        idea={selectedIdea}
        status={status}
        onClose={() => setSelectedIdea(null)}
        onExecute={handleExecuteTrade}
        onSyncLtp={handleSyncLtp}
        submitting={ticketSubmitting}
        error={ticketError}
      />

      <TradeDetailModal
        trade={
          selectedTradeRef
            ? [...(pnlData?.open_trades || []), ...(pnlData?.closed_trades || [])].find(
                (t) => t.id === selectedTradeRef.id && t.mode === selectedTradeRef.mode
              ) || null
            : null
        }
        onClose={() => setSelectedTradeRef(null)}
        onCloseTrade={handleCloseTrade}
      />
    </div>
  )
}
