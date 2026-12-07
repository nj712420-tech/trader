import React, { useEffect, useRef, useState } from 'react'
import { CrosshairMode, LineStyle, createChart } from 'lightweight-charts'
import { Check, LogOut, TrendingDown, TrendingUp } from 'lucide-react'
import { formatINR, formatISTDateTime, formatISTTime, formatNum } from '../utils/format'

const SYMBOLS = [
  { value: '^NSEI', label: 'NIFTY 50' },
  { value: '^NSEBANK', label: 'BANK NIFTY' },
  { value: 'RELIANCE.NS', label: 'RELIANCE' },
  { value: 'TCS.NS', label: 'TCS' },
  { value: 'INFY.NS', label: 'INFY' },
]

const INTERVALS = ['1m', '5m', '15m']
const RANGES = ['1d', '5d']

export default function TradingChart({
  symbol,
  onSymbolChange,
  interval,
  onIntervalChange,
  range,
  onRangeChange,
  chartData,
  liveTick,
  lastTickMs,
  loading,
  error,
  onQuickClose,
  onSyncLtp,
}) {
  const containerRef = useRef(null)
  const chartRef = useRef(null)
  const candleSeriesRef = useRef(null)
  const emaSeriesRef = useRef(null)
  const priceLinesRef = useRef([])
  const [hoverBar, setHoverBar] = useState(null)
  const [ltpInputs, setLtpInputs] = useState({})
  const [ageSec, setAgeSec] = useState(0)

  useEffect(() => {
    const id = setInterval(() => {
      if (lastTickMs) {
        setAgeSec(Math.max(0, Math.floor((Date.now() - lastTickMs) / 1000)))
      }
    }, 1000)
    return () => clearInterval(id)
  }, [lastTickMs])

  useEffect(() => {
    const el = containerRef.current
    if (!el) return

    const chart = createChart(el, {
      width: el.clientWidth,
      height: el.clientHeight || 440,
      layout: {
        background: { color: '#0B0E14' },
        textColor: '#94A3B8',
        fontFamily: "'JetBrains Mono', monospace",
        fontSize: 11,
      },
      grid: {
        vertLines: { color: '#141B26' },
        horzLines: { color: '#141B26' },
      },
      crosshair: {
        mode: CrosshairMode.Normal,
        vertLine: { color: '#334155', labelBackgroundColor: '#1E293B' },
        horzLine: { color: '#334155', labelBackgroundColor: '#1E293B' },
      },
      rightPriceScale: {
        borderColor: '#1E2636',
        scaleMargins: { top: 0.12, bottom: 0.12 },
      },
      timeScale: {
        borderColor: '#1E2636',
        timeVisible: true,
        secondsVisible: false,
        tickMarkFormatter: (time) => formatISTTime(time),
      },
      localization: {
        timeFormatter: (time) => formatISTDateTime(time),
      },
    })

    const candleSeries = chart.addCandlestickSeries({
      upColor: '#10B981',
      downColor: '#EF4444',
      borderVisible: false,
      wickUpColor: '#10B981',
      wickDownColor: '#EF4444',
    })

    const emaSeries = chart.addLineSeries({
      color: '#F59E0B',
      lineWidth: 1.5,
      priceLineVisible: false,
      lastValueVisible: false,
      title: 'EMA20',
    })

    chartRef.current = chart
    candleSeriesRef.current = candleSeries
    emaSeriesRef.current = emaSeries

    chart.subscribeCrosshairMove((param) => {
      if (!param || !param.time || !param.seriesData) {
        setHoverBar(null)
        return
      }
      const bar = param.seriesData.get(candleSeries)
      const ema = param.seriesData.get(emaSeries)
      if (bar) {
        setHoverBar({
          time: formatISTDateTime(param.time),
          ...bar,
          ema: ema?.value ?? null,
        })
      } else {
        setHoverBar(null)
      }
    })

    const ro = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const { width, height } = entry.contentRect
        if (width > 0 && height > 0) {
          chart.applyOptions({ width, height })
        }
      }
    })
    ro.observe(el)

    return () => {
      ro.disconnect()
      chart.remove()
      chartRef.current = null
      candleSeriesRef.current = null
      emaSeriesRef.current = null
      priceLinesRef.current = []
    }
  }, [])

  // Full series data load (only on symbol/interval/range reload)
  useEffect(() => {
    const candleSeries = candleSeriesRef.current
    const emaSeries = emaSeriesRef.current
    const chart = chartRef.current
    if (!candleSeries || !emaSeries || !chart || !chartData) return

    candleSeries.setData(chartData.candles || [])
    emaSeries.setData(chartData.ema20 || [])
    chart.timeScale().fitContent()
  }, [chartData])

  // Incremental candle update from fast 3s liveTick without resetting zoom/pan
  useEffect(() => {
    const candleSeries = candleSeriesRef.current
    if (!candleSeries || !liveTick || liveTick.symbol !== symbol) return
    if (liveTick.latest_candle) {
      try {
        candleSeries.update(liveTick.latest_candle)
      } catch {
        // Ignore if candle timestamp predates current series
      }
    }
  }, [liveTick, symbol])

  const activeTrades =
    liveTick && liveTick.symbol === symbol
      ? liveTick.active_trades || []
      : chartData?.active_trades || []

  // Update horizontal price lines cleanly on OR or activeTrades updates
  useEffect(() => {
    const candleSeries = candleSeriesRef.current
    if (!candleSeries || !chartData) return

    for (const line of priceLinesRef.current) {
      try {
        candleSeries.removePriceLine(line)
      } catch {
        // ignore
      }
    }
    priceLinesRef.current = []

    const addLine = (opts) => {
      if (opts.price === null || opts.price === undefined || Number.isNaN(Number(opts.price))) return
      priceLinesRef.current.push(candleSeries.createPriceLine(opts))
    }

    const or = chartData.opening_range || {}
    if (or.high) {
      addLine({
        price: or.high,
        color: 'rgba(245, 158, 11, 0.65)',
        lineWidth: 1,
        lineStyle: LineStyle.Dotted,
        axisLabelVisible: true,
        title: 'OR HIGH',
      })
    }
    if (or.low) {
      addLine({
        price: or.low,
        color: 'rgba(148, 163, 184, 0.55)',
        lineWidth: 1,
        lineStyle: LineStyle.Dotted,
        axisLabelVisible: true,
        title: 'OR LOW',
      })
    }

    for (const t of activeTrades) {
      const optLabel = t.mode === 'options' ? `${t.option_type} ₹${t.entry_price}` : 'BUY'
      const slOptLabel = t.mode === 'options' ? `${t.option_type} ₹${t.stop_loss} ` : ''
      const tgtOptLabel = t.mode === 'options' ? `${t.option_type} ₹${t.target_price} ` : ''
      addLine({
        price: t.chart_entry,
        color: '#38BDF8',
        lineWidth: 2,
        lineStyle: LineStyle.Solid,
        axisLabelVisible: true,
        title: `${t.mode === 'options' ? 'SPOT ' : ''}ENTRY #${t.id} (${optLabel})`,
      })
      addLine({
        price: t.chart_sl,
        color: '#EF4444',
        lineWidth: 1.5,
        lineStyle: LineStyle.Dashed,
        axisLabelVisible: true,
        title: `${t.mode === 'options' ? 'SPOT ' : ''}SL #${t.id} (${slOptLabel}-₹${Math.round(t.expected_max_loss)})`,
      })
      addLine({
        price: t.chart_target,
        color: '#10B981',
        lineWidth: 1.5,
        lineStyle: LineStyle.Dashed,
        axisLabelVisible: true,
        title: `${t.mode === 'options' ? 'SPOT ' : ''}TGT #${t.id} (${tgtOptLabel}+₹${Math.round(t.expected_profit)})`,
      })
    }
  }, [chartData, activeTrades])

  const lastBar =
    liveTick && liveTick.symbol === symbol && liveTick.latest_candle
      ? liveTick.latest_candle
      : chartData?.candles?.[chartData.candles.length - 1]
  const displayBar = hoverBar || (lastBar ? { ...lastBar, ema: chartData?.latest_ema20 } : null)
  const price =
    liveTick && liveTick.symbol === symbol && liveTick.price != null
      ? liveTick.price
      : chartData?.price
  const prevClose =
    liveTick && liveTick.symbol === symbol && liveTick.prev_close != null
      ? liveTick.prev_close
      : chartData?.prev_close
  const pctChg = price && prevClose ? ((price / prevClose - 1) * 100) : null
  const updatedIst =
    liveTick && liveTick.symbol === symbol && liveTick.updated_at_ist
      ? liveTick.updated_at_ist
      : chartData?.updated_at_ist
  const priceSource =
    liveTick && liveTick.symbol === symbol && liveTick.price_source
      ? liveTick.price_source
      : chartData?.price_source

  return (
    <section className="flex flex-col rounded-xl border border-[#1E2636] bg-[#121722] overflow-hidden h-full min-h-[500px]">
      {/* Chart Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#1E2636] px-3 py-2 bg-[#121722]">
        <div className="flex flex-wrap items-center gap-1.5">
          {SYMBOLS.map((s) => (
            <button
              key={s.value}
              onClick={() => onSymbolChange(s.value)}
              className={`px-2.5 py-1 rounded-md text-xs font-medium transition cursor-pointer ${
                symbol === s.value
                  ? 'bg-sky-500/20 text-sky-300 border border-sky-500/40'
                  : 'bg-[#0B0E14] text-slate-400 border border-[#1E2636] hover:text-slate-200'
              }`}
            >
              {s.label}
            </button>
          ))}
        </div>

        <div className="flex items-center gap-2">
          <div className="flex rounded-md border border-[#1E2636] bg-[#0B0E14] p-0.5">
            {INTERVALS.map((iv) => (
              <button
                key={iv}
                onClick={() => onIntervalChange(iv)}
                className={`px-2 py-0.5 text-[11px] font-mono-num rounded transition cursor-pointer ${
                  interval === iv ? 'bg-slate-700 text-slate-100' : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                {iv}
              </button>
            ))}
          </div>
          <div className="flex rounded-md border border-[#1E2636] bg-[#0B0E14] p-0.5">
            {RANGES.map((r) => (
              <button
                key={r}
                onClick={() => onRangeChange(r)}
                className={`px-2 py-0.5 text-[11px] font-mono-num rounded transition cursor-pointer ${
                  range === r ? 'bg-slate-700 text-slate-100' : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                {r.toUpperCase()}
              </button>
            ))}
          </div>
        </div>
      </div>

      {/* OHLCV Hover Strip */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#1E2636]/70 bg-[#0B0E14]/60 px-3 py-1.5 text-xs">
        <div className="flex flex-wrap items-center gap-3">
          <span className="font-semibold text-slate-100">{chartData?.symbol || symbol}</span>
          {price != null && (
            <span className="font-mono-num font-semibold text-slate-100 flex items-center gap-1.5">
              {formatNum(price)}
              {priceSource && (
                <span
                  className={`px-1.5 py-0.5 rounded text-[9px] font-sans font-semibold border ${
                    priceSource === 'ANGEL_LIVE'
                      ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-300'
                      : 'border-slate-600 bg-slate-800/60 text-slate-300'
                  }`}
                >
                  {priceSource === 'ANGEL_LIVE' ? 'ANGEL LIVE' : 'YAHOO'}
                </span>
              )}
              {pctChg !== null && (
                <span
                  className={`inline-flex items-center gap-0.5 text-[11px] ${
                    pctChg >= 0 ? 'text-emerald-400' : 'text-red-400'
                  }`}
                >
                  {pctChg >= 0 ? <TrendingUp className="h-3 w-3" /> : <TrendingDown className="h-3 w-3" />}
                  {pctChg >= 0 ? '+' : ''}
                  {pctChg.toFixed(2)}%
                </span>
              )}
            </span>
          )}
          {displayBar && (
            <div className="flex flex-wrap items-center gap-2.5 font-mono-num text-[11px] text-slate-400">
              {displayBar.time && <span className="text-slate-500">{displayBar.time}</span>}
              <span>O <strong className="text-slate-200">{formatNum(displayBar.open)}</strong></span>
              <span>H <strong className="text-slate-200">{formatNum(displayBar.high)}</strong></span>
              <span>L <strong className="text-slate-200">{formatNum(displayBar.low)}</strong></span>
              <span>C <strong className="text-slate-200">{formatNum(displayBar.close)}</strong></span>
              {displayBar.ema != null && (
                <span className="text-amber-400">EMA20 {formatNum(displayBar.ema)}</span>
              )}
            </div>
          )}
        </div>
        <div className="flex items-center gap-3 font-mono-num text-[11px] text-slate-400">
          {chartData?.opening_range?.high && (
            <span>
              OR (09:15–09:30):{' '}
              <span className="text-amber-300">{formatNum(chartData.opening_range.low)}</span>
              {' – '}
              <span className="text-amber-300">{formatNum(chartData.opening_range.high)}</span>
            </span>
          )}
          {updatedIst && (
            <span className="text-slate-500">
              {updatedIst} ({ageSec}s ago)
            </span>
          )}
        </div>
      </div>

      {/* Main Canvas + Active Trade Overlay */}
      <div className="relative flex-1 min-h-[400px]">
        <div ref={containerRef} className="w-full h-full min-h-[400px]" />

        {loading && !chartData && (
          <div className="absolute inset-0 flex items-center justify-center bg-[#0B0E14]/70 text-xs text-slate-400">
            Loading {symbol} intraday chart...
          </div>
        )}
        {error && (
          <div className="absolute top-3 left-3 rounded-lg border border-red-500/40 bg-red-950/80 px-3 py-1.5 text-xs text-red-200">
            {error}
          </div>
        )}

        {/* Active Open Trade Floating Overlay */}
        {activeTrades.length > 0 && (
          <div className="absolute top-3 left-3 z-10 flex flex-col gap-2 max-w-md">
            {activeTrades.map((t) => {
              const pnl = Number(t.unrealized_net_pnl || 0)
              const key = `${t.mode}-${t.id}`
              const ltpDraft = ltpInputs[key] ?? ''
              return (
                <div
                  key={key}
                  className="rounded-lg border border-sky-500/40 bg-[#0B0E14]/94 backdrop-blur px-3 py-2.5 shadow-xl"
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5 flex-wrap">
                      <span className="text-[11px] font-semibold text-sky-300">
                        ACTIVE #{t.id} • {t.contract}
                      </span>
                      <span
                        title={t.price_source_detail}
                        className={`px-1.5 py-0.5 rounded text-[9px] font-semibold ${
                          t.is_estimated
                            ? 'bg-amber-500/20 text-amber-300 border border-amber-500/40'
                            : 'bg-emerald-500/20 text-emerald-300 border border-emerald-500/40'
                        }`}
                      >
                        {t.price_source}
                      </span>
                    </div>
                    <button
                      onClick={() => onQuickClose(t)}
                      className="flex items-center gap-1 rounded bg-red-500/20 hover:bg-red-500/35 border border-red-500/40 px-2 py-0.5 text-[10px] font-semibold text-red-300 transition cursor-pointer"
                    >
                      <LogOut className="h-2.5 w-2.5" />
                      Square-Off Now
                    </button>
                  </div>

                  {/* Option Premium Row */}
                  <div className="mt-1.5 flex flex-wrap items-center justify-between gap-2 text-[11px] font-mono-num">
                    <span className="text-slate-200">
                      {t.mode === 'options' ? 'Prem: ' : ''}
                      Entry <strong>{formatINR(t.entry_price)}</strong> | Cur{' '}
                      <strong className={t.is_estimated ? 'text-amber-300' : 'text-sky-300'}>
                        {formatINR(t.live_price)}
                      </strong>
                    </span>
                    <span className={pnl >= 0 ? 'text-emerald-400 font-semibold' : 'text-red-400 font-semibold'}>
                      MTM {formatINR(pnl, true)}
                    </span>
                  </div>

                  {/* Option SL/TGT + Spot Reference Levels (Scale Clarity) */}
                  <div className="mt-0.5 text-[10px] font-mono-num text-slate-400">
                    {t.mode === 'options' ? (
                      <>
                        <div>
                          Opt SL {formatINR(t.stop_loss)} (-₹{Math.round(t.expected_max_loss)}) • TGT{' '}
                          {formatINR(t.target_price)} (+₹{Math.round(t.expected_profit)})
                        </div>
                        <div className="text-slate-500">
                          Spot Ref ({t.chart_scale}): Entry {formatNum(t.spot_entry)} | Live {formatNum(t.spot_live)} | SL{' '}
                          {formatNum(t.spot_sl)} | TGT {formatNum(t.spot_target)}
                        </div>
                      </>
                    ) : (
                      <div>
                        SL {formatINR(t.stop_loss)} (-₹{Math.round(t.expected_max_loss)}) • TGT{' '}
                        {formatINR(t.target_price)} (+₹{Math.round(t.expected_profit)})
                      </div>
                    )}
                  </div>

                  {/* Quick Sync Real Option LTP */}
                  {t.mode === 'options' && (
                    <div className="mt-2 pt-1.5 border-t border-[#1E2636] flex items-center justify-between gap-2">
                      <div className="flex items-center gap-1.5">
                        <input
                          type="number"
                          step="0.05"
                          placeholder={`Real LTP (e.g. ${t.live_price})`}
                          value={ltpDraft}
                          onChange={(e) =>
                            setLtpInputs((prev) => ({ ...prev, [key]: e.target.value }))
                          }
                          className="w-32 rounded border border-[#1E2636] bg-[#121722] px-2 py-0.5 text-[10px] font-mono-num text-slate-200 focus:border-sky-500 focus:outline-none"
                        />
                        <button
                          type="button"
                          disabled={!ltpDraft || Number(ltpDraft) <= 0}
                          onClick={() => {
                            onSyncLtp({
                              trade_id: t.id,
                              strike: t.strike,
                              option_type: t.option_type,
                              expiry: t.expiry,
                              ltp: Number(ltpDraft),
                            })
                            setLtpInputs((prev) => ({ ...prev, [key]: '' }))
                          }}
                          className="inline-flex items-center gap-1 rounded bg-sky-500/20 hover:bg-sky-500/35 disabled:opacity-40 border border-sky-500/40 px-2 py-0.5 text-[10px] font-semibold text-sky-300 transition cursor-pointer"
                        >
                          <Check className="h-2.5 w-2.5" />
                          Sync LTP
                        </button>
                      </div>
                      <span className="text-[10px] font-mono-num text-slate-500">
                        Updated {ageSec}s ago
                      </span>
                    </div>
                  )}
                </div>
              )
            })}
          </div>
        )}
      </div>
    </section>
  )
}
