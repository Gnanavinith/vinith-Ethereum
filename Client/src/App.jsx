import { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  getBucketStats,
  getConfig,
  getLatestBacktest,
  getSignals,
  getStatus,
  normalizeStatusResponse,
  runBacktest as apiRunBacktest,
  scanSignals as apiScanSignals,
  testTelegram as apiTestTelegram,
  wsURL,
} from './Api.jsx'
import Badge from './components/ui/Badge.jsx'
import Navbar from './components/Navbar.jsx'
import HeroStatusCard from './components/HeroStatusCard.jsx'
import RulesFiltersCard from './components/RulesFiltersCard.jsx'
import StatCard, { MiniSparkline } from './components/ui/StatCard.jsx'
import Toast from './components/ui/Toast.jsx'
import { PanelSkeleton } from './components/ui/Skeleton.jsx'
import { fmtDuration, fmtPct, fmtR, money } from './utils/formatters.js'

const PerformanceCharts = lazy(() => import('./components/PerformanceCharts.jsx'))
const TradingViewChart = lazy(() => import('./components/TradingViewChart.jsx'))
const SignalLedger = lazy(() => import('./components/SignalLedger.jsx'))
const BucketStatsPanel = lazy(() => import('./components/BucketStatsPanel.jsx'))
const BacktestPanel = lazy(() => import('./components/BacktestPanel.jsx'))
const AIAnalystCard = lazy(() => import('./components/AIAnalystCard.jsx'))

const TABS = [
  { id: 'overview', label: 'Overview', short: 'Overview' },
  { id: 'signals', label: 'Signals', short: 'Signals' },
  { id: 'stats', label: 'Stats', short: 'Stats' },
  { id: 'research', label: 'Backtest & AI', short: 'Backtest' },
]

function getEffectiveTheme(preference) {
  if (preference === 'dark' || preference === 'light') return preference
  if (typeof window !== 'undefined' && window.matchMedia?.('(prefers-color-scheme: dark)').matches) {
    return 'dark'
  }
  return 'light'
}

export default function App() {
  const [activeTab, setActiveTab] = useState('overview')
  const [themePref, setThemePref] = useState(() => {
    try { return localStorage.getItem('cta_theme') || 'auto' } catch { return 'auto' }
  })
  const [status, setStatus] = useState(null)
  const [cfg, setCfg] = useState(null)
  const [signals, setSignals] = useState([])
  const [signalLimit, setSignalLimit] = useState(100)
  const [bucketData, setBucketData] = useState(null)
  const [backtest, setBacktest] = useState(null)
  const [loadingInit, setLoadingInit] = useState(true)
  const [wsState, setWsState] = useState('reconnecting') // live | reconnecting | paused
  const [lastUpdateTs, setLastUpdateTs] = useState(null)
  const [nowSec, setNowSec] = useState(() => Math.floor(Date.now() / 1000))
  const [err, setErr] = useState(null)
  const [toast, setToast] = useState(null)
  const [scanning, setScanning] = useState(false)
  const [testingTg, setTestingTg] = useState(false)
  const [loadingBt, setLoadingBt] = useState(false)
  const [loadingBuckets, setLoadingBuckets] = useState(false)
  const [priceHistory, setPriceHistory] = useState([])
  const [manualBal, setManualBal] = useState(() => {
    try { return localStorage.getItem('cta_manual_balance_inr') || '' } catch { return '' }
  })
  const [editingBal, setEditingBal] = useState(false)
  const [balDraft, setBalDraft] = useState('')

  const inFlightRef = useRef(false)
  const lastPriceUiAtRef = useRef(0)

  // Apply theme attribute to :root cleanly
  useEffect(() => {
    const root = document.documentElement
    if (themePref === 'light' || themePref === 'dark') {
      root.setAttribute('data-theme', themePref)
    } else {
      root.removeAttribute('data-theme')
    }
    try { localStorage.setItem('cta_theme', themePref) } catch { /* noop */ }
  }, [themePref])

  const effectiveTheme = getEffectiveTheme(themePref)
  const toggleTheme = () => setThemePref(effectiveTheme === 'dark' ? 'light' : 'dark')

  // Throttle high-frequency price updates to <= 2 UI updates/sec (500ms)
  const recordPrice = useCallback((rawPrice) => {
    const num = Number(rawPrice)
    if (!Number.isFinite(num) || num <= 0) return
    const nowMs = Date.now()
    if (nowMs - lastPriceUiAtRef.current < 500) return
    lastPriceUiAtRef.current = nowMs
    setPriceHistory((prev) => {
      if (prev.length >= 2 && prev[prev.length - 1] === num) return prev
      return [...prev.slice(-39), num]
    })
  }, [])

  const fetchAll = useCallback(async (customLimit) => {
    if (inFlightRef.current) return
    inFlightRef.current = true
    const lim = customLimit ?? signalLimit
    try {
      const pStatus = getStatus().then((st) => {
        if (st) {
          const tsNow = Math.floor(Date.now() / 1000)
          setNowSec(tsNow)
          setStatus(st)
          recordPrice(st.price)
          setLastUpdateTs(tsNow)
          setLoadingInit(false)
        }
        return st
      }).catch(() => null)

      const pCfg = getConfig().then((c) => { if (c) setCfg(c); return c }).catch(() => null)
      const pSigs = getSignals(lim).then((sigs) => { if (Array.isArray(sigs)) setSignals(sigs); return sigs }).catch(() => null)

      await Promise.all([pStatus, pCfg, pSigs])
      setErr(null)
    } catch (e) {
      setErr(String(e))
    } finally {
      inFlightRef.current = false
      setLoadingInit(false)
    }
  }, [signalLimit, recordPrice])

  const refreshBuckets = useCallback(async () => {
    setLoadingBuckets(true)
    try {
      const b = await getBucketStats()
      if (b) setBucketData(b)
    } catch {
      setToast({ tone: 'warn', text: 'Failed to refresh Bayesian bucket stats.' })
    } finally {
      setLoadingBuckets(false)
    }
  }, [])

  const handleTabChange = useCallback(
    (tabId) => {
      setActiveTab(tabId)
      if (tabId === 'stats' && !bucketData && !loadingBuckets) {
        void refreshBuckets()
      }
      if (tabId === 'research' && !backtest && !loadingBt) {
        getLatestBacktest().then((bt) => {
          if (bt && !bt.error) setBacktest(bt)
        }).catch(() => {})
      }
    },
    [bucketData, loadingBuckets, refreshBuckets, backtest, loadingBt]
  )

  // Initial fetch, debounced 15s polling + Page Visibility pause
  useEffect(() => {
    let timer = null
    let tickTimer = null

    const startPolling = () => {
      if (timer) clearInterval(timer)
      if (tickTimer) clearInterval(tickTimer)
      timer = setInterval(() => {
        if (!document.hidden) void fetchAll()
      }, 15000)
      tickTimer = setInterval(() => {
        if (!document.hidden) setNowSec(Math.floor(Date.now() / 1000))
      }, 5000)
    }

    const onVisibility = () => {
      if (document.hidden) {
        if (timer) clearInterval(timer)
        if (tickTimer) clearInterval(tickTimer)
      } else {
        void fetchAll()
        startPolling()
      }
    }

    const initId = setTimeout(() => {
      if (!document.hidden) void fetchAll()
    }, 0)
    startPolling()
    document.addEventListener('visibilitychange', onVisibility)

    return () => {
      clearTimeout(initId)
      if (timer) clearInterval(timer)
      if (tickTimer) clearInterval(tickTimer)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [fetchAll])

  // WebSocket with exponential backoff + Page Visibility pause + 2Hz price throttling
  useEffect(() => {
    let ws = null
    let retryTimer = null
    let closedByClean = false
    let attempt = 0

    const connect = () => {
      if (document.hidden || closedByClean) {
        setWsState('paused')
        return
      }
      try {
        ws = new WebSocket(wsURL())
        ws.onopen = () => {
          attempt = 0
          setWsState('live')
        }
        ws.onclose = () => {
          if (closedByClean || document.hidden) return
          setWsState('reconnecting')
          const delay = Math.min(30000, 2000 * (2 ** Math.min(attempt, 4)))
          attempt += 1
          retryTimer = setTimeout(connect, delay)
        }
        ws.onerror = () => {
          try { if (ws) ws.close() } catch { /* noop */ }
        }
        ws.onmessage = (ev) => {
          try {
            const msg = JSON.parse(ev.data)
            const tsNow = Math.floor(Date.now() / 1000)
            setNowSec(tsNow)
            setLastUpdateTs(tsNow)
            if (msg.type === 'init' && msg.status) {
              const norm = normalizeStatusResponse(msg.status)
              setStatus(norm)
              recordPrice(norm.price)
            } else if (msg.type === 'signal_update') {
              void fetchAll()
            }
          } catch { /* ignore invalid WS frame */ }
        }
      } catch {
        setWsState('reconnecting')
        const delay = Math.min(30000, 2000 * (2 ** Math.min(attempt, 4)))
        attempt += 1
        retryTimer = setTimeout(connect, delay)
      }
    }

    const onVisibility = () => {
      if (document.hidden) {
        clearTimeout(retryTimer)
        try { if (ws) ws.close() } catch { /* noop */ }
        setWsState('paused')
      } else {
        attempt = 0
        connect()
      }
    }

    const deferId = setTimeout(connect, 150)
    document.addEventListener('visibilitychange', onVisibility)

    return () => {
      closedByClean = true
      clearTimeout(deferId)
      clearTimeout(retryTimer)
      try { if (ws) ws.close() } catch { /* noop */ }
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [fetchAll, recordPrice])

  const scanNow = async () => {
    setScanning(true)
    try {
      const res = await apiScanSignals()
      await fetchAll()
      setToast({
        tone: 'ok',
        text: `Scan complete: ${res.action}${res.reason ? ` — ${res.reason}` : ''}`,
      })
    } catch (e) {
      setToast({ tone: 'error', text: String(e) })
    } finally {
      setScanning(false)
    }
  }

  const sendTestTelegram = async () => {
    setTestingTg(true)
    try {
      const res = await apiTestTelegram()
      setToast({
        tone: res.success ? 'ok' : 'warn',
        text: res.success ? 'Telegram test alert delivered.' : `Telegram: ${res.detail}`,
      })
    } catch (e) {
      setToast({ tone: 'error', text: String(e) })
    } finally {
      setTestingTg(false)
    }
  }

  const runBacktest = async (params) => {
    setLoadingBt(true)
    try {
      const res = await apiRunBacktest(params)
      setBacktest(res)
    } catch (e) {
      setToast({ tone: 'error', text: String(e) })
    } finally {
      setLoadingBt(false)
    }
  }

  const loadOlderSignals = () => {
    const nextLim = signalLimit + 100
    setSignalLimit(nextLim)
    void fetchAll(nextLim)
  }

  const markPrice = Number(status?.price || 0)
  const activeSignal = status?.active_signal || null
  const latestSignal = activeSignal || status?.latest_signal || signals[0] || null
  const stats = status?.stats || {}
  const diag = status?.diagnostic || {}
  const smcDiag = diag?.smc || status?.smc || null

  const cooldownRem = status?.cooldown_until_ts
    ? Math.max(0, Math.round(Number(status.cooldown_until_ts) - nowSec))
    : 0

  const ageSec = lastUpdateTs !== null ? Math.max(0, nowSec - lastUpdateTs) : null
  const connLabel = ageSec !== null && ageSec > 120
    ? `Stale (${fmtDuration(ageSec)})`
    : wsState === 'live'
    ? `Live${ageSec !== null ? ` · ${ageSec}s` : ''}`
    : wsState === 'paused'
    ? 'Paused'
    : 'Reconnecting'
  const connTone = ageSec !== null && ageSec > 120 ? 'warn' : wsState === 'live' ? 'long' : 'info'

  const resolvedCount = Number(stats.resolved_trades ?? (Number(stats.wins ?? 0) + Number(stats.losses ?? 0)))
  const lowSampleWinRate = resolvedCount < 30

  const displayAmount = manualBal
    ? Number(manualBal)
    : Number(status?.account_balance?.amount ?? 1000)
  const displayCcy = status?.account_balance?.currency === 'USD' ? '$' : '₹'
  const riskPct = Number(cfg?.smc?.risk_per_trade_pct ?? 0.5)
  const riskPerTradeAmt = (displayAmount * riskPct) / 100

  const sparkValues = useMemo(() => {
    if (priceHistory.length >= 2) return priceHistory
    return markPrice > 0 ? [markPrice, markPrice] : []
  }, [priceHistory, markPrice])

  return (
    <div className="min-h-[100dvh] bg-[var(--bg)] text-[var(--text)] pb-28 md:pb-8">
      <Navbar
        tabs={TABS}
        activeTab={activeTab}
        onTab={handleTabChange}
        counts={{ signals: signals.length }}
        priceText={markPrice > 0 ? money(markPrice) : '—'}
        signalText={activeSignal ? activeSignal.status : 'Scanning'}
        connTone={connTone}
        connLabel={connLabel}
        onScan={scanNow}
        scanning={scanning}
        onTestTelegram={sendTestTelegram}
        testingTg={testingTg}
        isDark={effectiveTheme === 'dark'}
        onToggleTheme={toggleTheme}
      />

      <main className="max-w-[1280px] mx-auto px-4 pt-4 sm:pt-6 space-y-4 sm:space-y-6">
        {err && (
          <div role="alert" className="rounded-[12px] border border-[var(--short)]/35 bg-[var(--short-bg)] text-[var(--short-text)] p-3 text-[0.875rem] flex items-center justify-between gap-2">
            <span>{err}</span>
            <button type="button" onClick={() => setErr(null)} className="min-h-[44px] px-2 underline text-xs cursor-pointer">
              Dismiss
            </button>
          </div>
        )}

        {/* OVERVIEW TAB */}
        {activeTab === 'overview' && (
          <div className="space-y-4 sm:space-y-6">
            <HeroStatusCard
              loading={loadingInit && !status}
              activeSignal={activeSignal}
              latestSignal={latestSignal}
              cooldownRem={cooldownRem}
              smcDiag={smcDiag}
              cfg={cfg}
              livePrice={markPrice}
              nowSec={nowSec}
              bucketEstimate={status?.bucket_estimate}
            />

            {/* 4-Item KPI Strip (constant geometry to minimize CLS) */}
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 sm:gap-4">
              <StatCard
                label="Mark Price"
                value={markPrice > 0 ? money(markPrice) : '—'}
                sparkline={<MiniSparkline values={sparkValues} />}
                sub={`${status?.symbol || 'ETHUSD'} · Bias ${smcDiag?.htf_bias ?? 'SCANNING'} · ${diag?.regime || 'REGIME'}`}
              />

              <StatCard
                label="Net R"
                value={status ? fmtR(stats.net_r ?? 0) : '—'}
                toneClass={(stats.net_r ?? 0) >= 0 ? 'text-[var(--long-text)]' : 'text-[var(--short-text)]'}
                sub={`Avg ${fmtR(stats.average_rr ?? 0)} · Max DD ${Number(stats.max_drawdown_r ?? 0).toFixed(2)}R`}
              />

              <StatCard
                label="Win Rate"
                value={
                  !status ? '—' : lowSampleWinRate ? (
                    <span className="font-sans text-[1rem] font-normal text-[var(--text-muted)]">
                      n={resolvedCount} (too few)
                    </span>
                  ) : (
                    fmtPct(stats.win_rate_pct ?? 0)
                  )
                }
                badge={status && lowSampleWinRate ? <Badge tone="warn">insufficient data</Badge> : null}
                sub={`${stats.wins ?? 0}W / ${stats.losses ?? 0}L · ${stats.total_signals ?? 0} signals (${stats.expired_or_invalidated ?? 0} skipped)`}
              />

              <StatCard
                label="Risk per Trade"
                action={
                  status?.account_balance?.source !== 'delta_live' && !editingBal ? (
                    <button
                      type="button"
                      onClick={() => {
                        const envAmt = status?.account_balance?.amount ?? ''
                        setBalDraft(manualBal || String(envAmt))
                        setEditingBal(true)
                      }}
                      className="text-[0.75rem] font-medium text-[var(--primary)] underline cursor-pointer"
                    >
                      Edit
                    </button>
                  ) : null
                }
                value={
                  editingBal ? (
                    <form
                      className="flex items-center gap-1.5"
                      onSubmit={(e) => {
                        e.preventDefault()
                        try { localStorage.setItem('cta_manual_balance_inr', balDraft.trim()) } catch { /* noop */ }
                        setManualBal(balDraft.trim())
                        setEditingBal(false)
                      }}
                    >
                      <input
                        aria-label="Reference capital amount"
                        value={balDraft}
                        onChange={(e) => setBalDraft(e.target.value)}
                        className="w-full min-h-[36px] rounded-[6px] border border-[var(--border)] bg-[var(--surface-2)] px-2 text-[0.875rem]"
                      />
                      <button type="submit" className="min-h-[36px] rounded-[6px] bg-[var(--primary)] text-[var(--primary-fg)] px-2.5 text-[0.75rem] cursor-pointer">
                        Save
                      </button>
                    </form>
                  ) : (
                    `${displayCcy}${riskPerTradeAmt.toFixed(2)}`
                  )
                }
                sub={`${riskPct}% of ${displayCcy}${displayAmount.toLocaleString(undefined, { maximumFractionDigits: 2 })} ref`}
              />
            </div>

            <RulesFiltersCard cfg={cfg} diag={diag} smcDiag={smcDiag} />

            <Suspense fallback={<PanelSkeleton />}>
              <PerformanceCharts signals={signals} />
            </Suspense>

            <Suspense fallback={<PanelSkeleton height="min-h-[360px]" />}>
              <TradingViewChart
                defaultSymbol="BINANCE:ETHUSDT"
                activeSignal={activeSignal}
                themeMode={effectiveTheme}
              />
            </Suspense>
          </div>
        )}

        {/* SIGNALS TAB */}
        {activeTab === 'signals' && (
          <Suspense fallback={<PanelSkeleton />}>
            <SignalLedger
              signals={signals}
              loading={loadingInit && signals.length === 0}
              onLoadMore={loadOlderSignals}
              hasMore={signals.length >= signalLimit}
            />
          </Suspense>
        )}

        {/* STATS TAB */}
        {activeTab === 'stats' && (
          <Suspense fallback={<PanelSkeleton />}>
            <BucketStatsPanel
              bucketData={bucketData}
              onRefresh={refreshBuckets}
              loading={loadingBuckets}
            />
          </Suspense>
        )}

        {/* BACKTEST & AI TAB */}
        {activeTab === 'research' && (
          <Suspense fallback={<PanelSkeleton />}>
            <div className="space-y-6">
              <BacktestPanel backtest={backtest} loading={loadingBt} onRun={runBacktest} />
              <AIAnalystCard onNotify={setToast} />
            </div>
          </Suspense>
        )}
      </main>

      <Toast toast={toast} onDismiss={() => setToast(null)} />
    </div>
  )
}
