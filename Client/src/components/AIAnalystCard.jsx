import { useState, useEffect } from 'react'
import Badge from './ui/Badge.jsx'
import Card from './ui/Card.jsx'
import { Skeleton } from './ui/Skeleton.jsx'
import { getAIAnalysis, generateAIAnalysis } from '../Api.jsx'

export default function AIAnalystCard({ onNotify }) {
  const [analysis, setAnalysis] = useState(null)
  const [initialLoading, setInitialLoading] = useState(true)
  const [loading, setLoading] = useState(false)
  const [broadcasting, setBroadcasting] = useState(false)
  const [errMsg, setErrMsg] = useState(null)

  useEffect(() => {
    let active = true
    getAIAnalysis()
      .then((res) => {
        if (active && res && res.success && res.analysis) setAnalysis(res.analysis)
      })
      .catch(() => null)
      .finally(() => {
        if (active) setInitialLoading(false)
      })
    return () => { active = false }
  }, [])

  const handleRefresh = async () => {
    setLoading(true)
    setErrMsg(null)
    try {
      const res = await generateAIAnalysis(false)
      if (res && res.success && res.analysis) {
        setAnalysis(res.analysis)
        if (onNotify) onNotify({ tone: 'ok', text: 'AI market assessment refreshed.' })
      } else {
        setErrMsg(res?.error || 'Failed to generate AI analysis')
      }
    } catch (e) {
      setErrMsg(String(e))
    } finally {
      setLoading(false)
    }
  }

  const handleSendToTelegram = async () => {
    setBroadcasting(true)
    setErrMsg(null)
    try {
      const res = await generateAIAnalysis(true)
      if (res && res.success) {
        if (res.analysis) setAnalysis(res.analysis)
        const tgDetail = res?.dispatch?.details?.telegram
        const isOk = Boolean(res?.dispatch?.telegram)
        if (onNotify) {
          onNotify({
            tone: isOk ? 'ok' : 'warn',
            text: isOk
              ? 'AI analysis sent to Telegram.'
              : `Telegram: ${tgDetail || 'Check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID'}`,
          })
        }
      } else {
        setErrMsg(res?.error || 'Dispatch failed')
      }
    } catch (e) {
      setErrMsg(String(e))
    } finally {
      setBroadcasting(false)
    }
  }

  const isBull = analysis?.bias?.includes('BULL')
  const isBear = analysis?.bias?.includes('BEAR')
  const biasTone = isBull ? 'long' : isBear ? 'short' : 'warn'

  return (
    <Card className="space-y-4">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 pb-3 border-b border-[var(--border)]">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-[1.25rem] font-semibold text-[var(--text)]">
              Gemini Market Intelligence
            </h2>
            <Badge tone="neutral">{analysis?.model || 'Advisory Only'}</Badge>
          </div>
          <p className="text-[0.75rem] text-[var(--text-muted)] mt-0.5">
            Advisory regime commentary &amp; tactical context (never triggers orders)
          </p>
        </div>

        <div className="flex items-center gap-2 shrink-0">
          <button
            type="button"
            onClick={handleRefresh}
            disabled={loading || broadcasting}
            className="min-h-[44px] rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] text-[var(--text)] text-[0.875rem] font-medium px-3.5 py-2 hover:bg-[var(--border)]/50 disabled:opacity-50 cursor-pointer"
          >
            {loading ? 'Analyzing…' : 'Refresh AI'}
          </button>
          <button
            type="button"
            onClick={handleSendToTelegram}
            disabled={loading || broadcasting}
            className="min-h-[44px] rounded-[8px] bg-[var(--primary)] text-[var(--primary-fg)] text-[0.875rem] font-medium px-3.5 py-2 hover:opacity-90 disabled:opacity-50 cursor-pointer"
          >
            {broadcasting ? 'Sending…' : 'Send to Telegram'}
          </button>
        </div>
      </div>

      {errMsg && (
        <div className="rounded-[8px] border border-[var(--short)]/35 bg-[var(--short-bg)] text-[var(--short-text)] p-3 text-[0.875rem]">
          {errMsg}
        </div>
      )}

      {initialLoading && !analysis ? (
        <div className="space-y-3">
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
            <Skeleton className="h-16" />
            <Skeleton className="h-16" />
            <Skeleton className="h-16" />
            <Skeleton className="h-16" />
          </div>
          <Skeleton className="h-20" />
        </div>
      ) : (
        <>
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-[0.75rem]">
            <div className="rounded-[8px] bg-[var(--surface-2)] p-3 border border-[var(--border)]">
              <div className="text-[var(--text-muted)]">AI Stance</div>
              <div className="mt-1.5 flex items-center gap-1.5">
                <Badge tone={biasTone}>{analysis?.bias || 'PENDING'}</Badge>
                <span className="font-mono text-[var(--text-muted)]">({analysis?.confidence || '—'})</span>
              </div>
            </div>

            <div className="rounded-[8px] bg-[var(--surface-2)] p-3 border border-[var(--border)]">
              <div className="text-[var(--text-muted)]">Market Regime</div>
              <div className="font-mono font-semibold text-[0.875rem] mt-1.5 text-[var(--text)]">{analysis?.regime || '—'}</div>
            </div>

            <div className="rounded-[8px] bg-[var(--surface-2)] p-3 border border-[var(--border)]">
              <div className="text-[var(--text-muted)]">Key Support</div>
              <div className="font-mono font-semibold text-[0.875rem] text-[var(--long-text)] mt-1.5 tabular-nums">{analysis?.key_support || '—'}</div>
            </div>

            <div className="rounded-[8px] bg-[var(--surface-2)] p-3 border border-[var(--border)]">
              <div className="text-[var(--text-muted)]">Key Resistance</div>
              <div className="font-mono font-semibold text-[0.875rem] text-[var(--short-text)] mt-1.5 tabular-nums">{analysis?.key_resistance || '—'}</div>
            </div>
          </div>

          <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-3.5 space-y-1">
            <div className="text-[0.75rem] font-medium text-[var(--text-muted)]">Executive Summary</div>
            <div className="text-[0.875rem] leading-relaxed text-[var(--text)]">
              {analysis?.summary || 'Click Refresh AI to evaluate current ETHUSD structure and risk stance.'}
            </div>
          </div>

          {analysis?.insights && analysis.insights.length > 0 && (
            <ul className="space-y-2 text-[0.875rem] text-[var(--text)]">
              {analysis.insights.map((insight, idx) => (
                <li key={idx} className="flex items-start gap-2.5 rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)]/50 p-3">
                  <span className="font-mono text-[0.75rem] text-[var(--primary)] font-semibold shrink-0 mt-0.5">0{idx + 1}</span>
                  <span className="leading-snug">{insight}</span>
                </li>
              ))}
            </ul>
          )}

          {analysis?.iso_time && (
            <div className="text-right font-mono text-[0.75rem] text-[var(--text-muted)]">
              Evaluated: {analysis.iso_time}
            </div>
          )}
        </>
      )}
    </Card>
  )
}
