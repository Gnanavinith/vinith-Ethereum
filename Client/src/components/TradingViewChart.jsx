import { useEffect, useRef, memo, useState } from 'react'
import Card from './ui/Card.jsx'
import Badge from './ui/Badge.jsx'
import { money } from '../utils/formatters.js'

const POPULAR_SYMBOLS = [
  { label: 'ETH/USDT (Binance)', value: 'BINANCE:ETHUSDT' },
  { label: 'ETH/USD (Coinbase)', value: 'COINBASE:ETHUSD' },
  { label: 'ETH/USD (Bitstamp)', value: 'BITSTAMP:ETHUSD' },
]

function TradingViewChart({ defaultSymbol = 'BINANCE:ETHUSDT', activeSignal = null, themeMode = 'light' }) {
  const sentinelRef = useRef(null)
  const containerRef = useRef(null)
  const [userSymbol, setUserSymbol] = useState(null)
  const selectedSymbol = userSymbol || defaultSymbol
  const [timeframe, setTimeframe] = useState('15')
  const [inView, setInView] = useState(false)
  const [fullscreen, setFullscreen] = useState(false)

  // Lazy-load external TradingView widget only when scrolled into view or clicked
  useEffect(() => {
    const el = sentinelRef.current
    if (!el || inView) return undefined
    if (typeof IntersectionObserver === 'undefined') {
      const id = setTimeout(() => setInView(true), 50)
      return () => clearTimeout(id)
    }
    const obs = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting && e.intersectionRatio >= 0.2)) {
          setInView(true)
          obs.disconnect()
        }
      },
      { threshold: 0.2 }
    )
    obs.observe(el)
    return () => obs.disconnect()
  }, [inView])

  useEffect(() => {
    if (!inView) return undefined
    const container = containerRef.current
    if (!container) return undefined
    container.innerHTML = ''

    const widgetContainer = document.createElement('div')
    widgetContainer.className = 'tradingview-widget-container'
    widgetContainer.style.height = '100%'
    widgetContainer.style.width = '100%'

    const widgetDiv = document.createElement('div')
    widgetDiv.className = 'tradingview-widget-container__widget'
    widgetDiv.style.height = '100%'
    widgetDiv.style.width = '100%'
    widgetContainer.appendChild(widgetDiv)

    const script = document.createElement('script')
    script.src = 'https://s3.tradingview.com/external-embedding/embed-widget-advanced-chart.js'
    script.type = 'text/javascript'
    script.async = true
    script.innerHTML = JSON.stringify({
      autosize: true,
      symbol: selectedSymbol,
      interval: timeframe,
      timezone: 'exchange',
      theme: themeMode === 'dark' ? 'dark' : 'light',
      style: '1',
      locale: 'en',
      enable_publishing: false,
      allow_symbol_change: true,
      calendar: false,
      hide_top_toolbar: false,
      hide_legend: false,
      save_image: true,
      studies: ['STD;EMA', 'STD;RSI'],
      support_host: 'https://www.tradingview.com',
    })

    widgetContainer.appendChild(script)
    container.appendChild(widgetContainer)

    return () => {
      if (container) container.innerHTML = ''
    }
  }, [inView, selectedSymbol, timeframe, themeMode])

  const chartHeight = fullscreen ? 'h-[78dvh]' : 'h-[320px] sm:h-[440px] lg:h-[500px]'

  return (
    <Card className={`flex flex-col space-y-3 ${fullscreen ? 'fixed inset-3 z-50 shadow-[var(--shadow-md)]' : ''}`}>
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 pb-3 border-b border-[var(--border)]">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-[1.125rem] font-semibold text-[var(--text)]">
              Market Chart
            </h2>
            <Badge tone="neutral">Source: TradingView ({selectedSymbol})</Badge>
          </div>
          <p className="text-[0.75rem] text-[var(--text-muted)]">
            Delta Exchange India ETHUSD signals mapped over real-time market structure
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="flex items-center rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-0.5">
            {['1', '5', '15', '60', 'D'].map((tf) => (
              <button
                key={tf}
                type="button"
                onClick={() => setTimeframe(tf)}
                className={`min-h-[38px] px-2.5 text-[0.75rem] font-mono font-medium rounded-[6px] cursor-pointer transition-colors ${
                  timeframe === tf
                    ? 'bg-[var(--primary)] text-[var(--primary-fg)]'
                    : 'text-[var(--text-muted)] hover:text-[var(--text)]'
                }`}
              >
                {tf === '60' ? '1H' : tf === 'D' ? '1D' : `${tf}m`}
              </button>
            ))}
          </div>

          <select
            aria-label="Chart symbol feed"
            value={selectedSymbol}
            onChange={(e) => setUserSymbol(e.target.value)}
            className="min-h-[44px] rounded-[8px] bg-[var(--surface)] border border-[var(--border)] text-[0.75rem] px-2.5 font-mono text-[var(--text)] cursor-pointer"
          >
            {POPULAR_SYMBOLS.map((s) => (
              <option key={s.value} value={s.value}>
                {s.label}
              </option>
            ))}
          </select>

          <button
            type="button"
            onClick={() => setFullscreen((f) => !f)}
            aria-label={fullscreen ? 'Exit chart fullscreen' : 'Open chart fullscreen'}
            className="min-h-[44px] px-3 rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] text-[var(--text)] text-[0.75rem] font-medium hover:bg-[var(--border)]/50 cursor-pointer"
          >
            {fullscreen ? 'Exit Full' : 'Fullscreen'}
          </button>
        </div>
      </div>

      {activeSignal && (
        <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] px-3 py-2 flex flex-wrap items-center gap-x-5 gap-y-1.5 font-mono text-[0.75rem] tabular-nums">
          <span className="font-semibold text-[var(--text)]">Signal Overlay Levels:</span>
          <span className="text-[var(--primary)]">Entry {money(activeSignal.entry_price)}</span>
          <span className="text-[var(--short-text)]">SL {money(activeSignal.stop_loss)}</span>
          <span className="text-[var(--long-text)]">TP1 {money(activeSignal.tp1)}</span>
          <span className="text-[var(--long-text)]">TP2 {money(activeSignal.tp2)}</span>
        </div>
      )}

      <div ref={sentinelRef} className={`relative w-full ${chartHeight} rounded-[8px] overflow-hidden border border-[var(--border)] bg-[var(--surface-2)]`}>
        {inView ? (
          <div ref={containerRef} className="w-full h-full" />
        ) : (
          <div className="w-full h-full grid place-items-center p-6 text-center space-y-2">
            <div className="space-y-2">
              <div className="text-[0.875rem] font-medium text-[var(--text)]">
                Interactive TradingView chart ready (scroll or click to load)
              </div>
              <button
                type="button"
                onClick={() => setInView(true)}
                className="min-h-[44px] rounded-[8px] bg-[var(--primary)] text-[var(--primary-fg)] px-4 py-2 text-[0.875rem] font-medium cursor-pointer"
              >
                Load Chart Widget
              </button>
            </div>
          </div>
        )}
      </div>
    </Card>
  )
}

export default memo(TradingViewChart)
