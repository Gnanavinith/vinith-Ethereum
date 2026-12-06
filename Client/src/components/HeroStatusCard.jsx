import Badge from './ui/Badge.jsx'
import Card from './ui/Card.jsx'
import Gauge from './ui/Gauge.jsx'
import StatusPill from './ui/StatusPill.jsx'
import { directionMeta, fmtDuration, fmtPct, fmtR, money } from '../utils/formatters.js'

function deriveHeroState(activeSignal, latestSignal, cooldownRem, smcDiag, cfg, livePrice, nowSec, loading) {
  const expiryBars = Number(cfg?.smc?.expiry_bars ?? 48)
  const tfSecs = cfg?.signal?.timeframe === '1h' ? 3600 : 900

  if (activeSignal) {
    const isLong = String(activeSignal.direction).toUpperCase() === 'LONG'
    const entry = Number(activeSignal.entry_price || 0)
    const sl = Number(activeSignal.stop_loss || 0)
    const tp1 = Number(activeSignal.tp1 || 0)
    const tp2 = Number(activeSignal.tp2 || tp1 || 0)
    const riskDist = Math.abs(entry - sl)
    const spot = Number(livePrice || entry)

    const distSlPct = spot > 0 && sl > 0 ? ((sl - spot) / spot) * 100 : null
    const distTp1Pct = spot > 0 && tp1 > 0 ? ((tp1 - spot) / spot) * 100 : null
    const distSlR = riskDist > 0 && spot > 0 ? (isLong ? (sl - spot) : (spot - sl)) / riskDist : null
    const distTp1R = riskDist > 0 && spot > 0 ? (isLong ? (tp1 - spot) : (spot - tp1)) / riskDist : null
    const unrealizedR =
      activeSignal.status === 'ACTIVE' && riskDist > 0 && spot > 0
        ? (isLong ? spot - entry : entry - spot) / riskDist
        : null

    const expiryAt = Number(activeSignal.created_ts || nowSec) + expiryBars * tfSecs
    const timeToExpirySec = activeSignal.status === 'PENDING_ENTRY' ? Math.max(0, expiryAt - nowSec) : null

    if (activeSignal.status === 'PENDING_ENTRY') {
      const sideVerb = isLong ? 'BUY limit' : 'SELL limit'
      return {
        signal: activeSignal,
        headline: 'Entry pending',
        actionLine: `Place ${sideVerb} at ${money(entry)}, stop at ${money(sl)}, TP1 at ${money(tp1)}.`,
        distSlPct,
        distTp1Pct,
        distSlR,
        distTp1R,
        unrealizedR: 0,
        timeToExpirySec,
      }
    }

    const actionLine = activeSignal.tp1_hit
      ? `TP1 reached — move stop to breakeven (${money(entry)}) and trail toward TP2 (${money(tp2)}).`
      : `Hold manual position with stop at ${money(sl)}; partial TP1 target at ${money(tp1)}.`

    return {
      signal: activeSignal,
      headline: 'Trade active',
      actionLine,
      distSlPct,
      distTp1Pct,
      distSlR,
      distTp1R,
      unrealizedR,
      timeToExpirySec: null,
    }
  }

  if (cooldownRem > 0) {
    return {
      signal: latestSignal,
      headline: 'Cooldown active',
      actionLine: `Nothing to do — post-signal cooldown ends in ${fmtDuration(cooldownRem)}.`,
      distSlPct: null,
      distTp1Pct: null,
      distSlR: null,
      distTp1R: null,
      unrealizedR: null,
      timeToExpirySec: null,
    }
  }

  if (latestSignal) {
    const rText = latestSignal.realized_r !== null && latestSignal.realized_r !== undefined
      ? ` (${fmtR(latestSignal.realized_r)})`
      : ''
    return {
      signal: latestSignal,
      headline: 'Last trade closed',
      actionLine: `Nothing to do — awaiting next HTF sweep & 15m CHoCH/BOS (${latestSignal.status}${rText}).`,
      distSlPct: null,
      distTp1Pct: null,
      distSlR: null,
      distTp1R: null,
      unrealizedR: latestSignal.realized_r,
      timeToExpirySec: null,
    }
  }

  return {
    signal: null,
    headline: 'Waiting for setup',
    actionLine: loading
      ? 'Nothing to do — syncing latest 15m / 1H / 4H ETHUSD signal state.'
      : `Nothing to do — ${smcDiag?.reason || 'monitoring 15m / 1H / 4H ETHUSD structure.'}`,
    distSlPct: null,
    distTp1Pct: null,
    distSlR: null,
    distTp1R: null,
    unrealizedR: null,
    timeToExpirySec: null,
  }
}

export default function HeroStatusCard({
  loading,
  activeSignal,
  latestSignal,
  cooldownRem,
  smcDiag,
  cfg,
  livePrice,
  nowSec,
  bucketEstimate,
}) {
  const state = deriveHeroState(activeSignal, latestSignal, cooldownRem, smcDiag, cfg, livePrice, nowSec, loading)
  const sig = state.signal
  const dir = sig ? directionMeta(sig.direction) : null

  return (
    <Card className="space-y-4">
      <div className="space-y-3 border-b border-[var(--border)] pb-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="space-y-1.5 min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-[0.75rem] font-medium uppercase tracking-wider text-[var(--text-muted)]">
                Current status
              </span>
              <Badge tone="warn">MANUAL ONLY</Badge>
              {sig ? <StatusPill status={sig.status} /> : <Badge tone="muted">Scanning</Badge>}
            </div>
            <h1 className="text-[1.75rem] sm:text-[2.5rem] font-semibold leading-[1.15] text-[var(--text)]">
              {state.headline}
            </h1>
          </div>

          <div className="flex flex-col items-start sm:items-end gap-1.5 shrink-0 min-w-[130px]">
            {dir ? (
              <Badge tone={dir.tone} className="text-[0.875rem] px-3 py-1 font-mono">
                {dir.label}
              </Badge>
            ) : (
              <Badge tone="neutral" className="text-[0.875rem] px-3 py-1 font-mono">
                FLAT / STANDBY
              </Badge>
            )}
            <span className="text-[0.75rem] font-mono text-[var(--text-muted)] whitespace-nowrap">
              {sig ? `${sig.setup_type || 'SMC'} · ${sig.session || 'UTC'} · ${sig.timeframe || '15m'}` : '15m · 1H/4H SMC'}
            </span>
          </div>
        </div>

        <p className="w-full text-[0.875rem] sm:text-[1rem] text-[var(--text)] bg-[var(--surface-2)] border border-[var(--border)] rounded-[8px] px-3 py-2 font-medium min-h-[52px] sm:min-h-[42px] flex items-center">
          <span>What to do now: <span className="font-normal">{state.actionLine}</span></span>
        </p>
      </div>

      {/* Fixed-geometry metrics grid avoids CLS when signal payload hydrates */}
      <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-8 gap-2.5 text-[0.75rem]">
        <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-2.5">
          <div className="text-[var(--text-muted)] whitespace-nowrap">Entry</div>
          <div className="font-mono font-semibold text-[0.875rem] tabular-nums mt-0.5 whitespace-nowrap">{sig ? money(sig.entry_price) : '—'}</div>
        </div>
        <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-2.5">
          <div className="text-[var(--text-muted)] whitespace-nowrap">Stop Loss</div>
          <div className="font-mono font-semibold text-[0.875rem] text-[var(--short-text)] tabular-nums mt-0.5 whitespace-nowrap">{sig ? money(sig.stop_loss) : '—'}</div>
        </div>
        <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-2.5">
          <div className="text-[var(--text-muted)] whitespace-nowrap">TP1 {sig?.rr_ratio ? `(1:${sig.rr_ratio})` : ''}</div>
          <div className="font-mono font-semibold text-[0.875rem] text-[var(--long-text)] tabular-nums mt-0.5 whitespace-nowrap">{sig ? money(sig.tp1) : '—'}</div>
        </div>
        <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-2.5">
          <div className="text-[var(--text-muted)] whitespace-nowrap">TP2 {sig ? `(1:${sig.rr_tp2 ?? sig.rr_ratio})` : ''}</div>
          <div className="font-mono font-semibold text-[0.875rem] text-[var(--long-text)] tabular-nums mt-0.5 whitespace-nowrap">{sig ? money(sig.tp2) : '—'}</div>
        </div>
        <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-2.5">
          <div className="text-[var(--text-muted)]">Dist to SL</div>
          <div className="font-mono font-medium text-[0.875rem] tabular-nums mt-0.5">
            {state.distSlPct !== null ? `${Math.abs(state.distSlPct).toFixed(2)}% (${fmtR(state.distSlR)})` : '—'}
          </div>
        </div>
        <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-2.5">
          <div className="text-[var(--text-muted)]">Dist to TP1</div>
          <div className="font-mono font-medium text-[0.875rem] tabular-nums mt-0.5">
            {state.distTp1Pct !== null ? `${Math.abs(state.distTp1Pct).toFixed(2)}% (${fmtR(state.distTp1R)})` : '—'}
          </div>
        </div>
        <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-2.5">
          <div className="text-[var(--text-muted)]">{activeSignal ? 'Unrealized R' : 'Realized R'}</div>
          <div className={`font-mono font-semibold text-[0.875rem] tabular-nums mt-0.5 ${
            (state.unrealizedR ?? 0) > 0 ? 'text-[var(--long-text)]' : (state.unrealizedR ?? 0) < 0 ? 'text-[var(--short-text)]' : 'text-[var(--text)]'
          }`}>
            {fmtR(state.unrealizedR)}
          </div>
        </div>
        <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)] p-2.5">
          <div className="text-[var(--text-muted)]">Time to Expiry</div>
          <div className="font-mono font-medium text-[0.875rem] tabular-nums mt-0.5">
            {state.timeToExpirySec !== null ? fmtDuration(state.timeToExpirySec) : activeSignal ? 'Active' : sig ? 'Closed' : '—'}
          </div>
        </div>
      </div>

      <Gauge signal={sig} currentPrice={livePrice} />

      <div className="rounded-[8px] border border-[var(--border)] bg-[var(--surface-2)]/70 p-3 flex flex-wrap items-center justify-between gap-2 text-[0.75rem] min-h-[44px]">
        {bucketEstimate ? (
          <>
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-medium text-[var(--text)]">Prior Bucket: {bucketEstimate.label}</span>
              {Number(bucketEstimate.n || 0) < 30 ? (
                <Badge tone="warn">insufficient data (n={bucketEstimate.n})</Badge>
              ) : (
                <Badge tone="long">n={bucketEstimate.n}</Badge>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-4 font-mono tabular-nums">
              <span>P(win) {fmtPct(Number(bucketEstimate.p_win || 0) * 100)}</span>
              <span className="text-[var(--text-muted)]">
                90% CI [{fmtPct(Number(bucketEstimate.p_low || 0) * 100)}, {fmtPct(Number(bucketEstimate.p_high || 0) * 100)}]
              </span>
              <span className={Number(bucketEstimate.ev_R) >= 0 ? 'text-[var(--long-text)] font-semibold' : 'text-[var(--short-text)] font-semibold'}>
                EV {Number(bucketEstimate.ev_R) >= 0 ? '+' : ''}{Number(bucketEstimate.ev_R || 0).toFixed(3)}R
              </span>
            </div>
          </>
        ) : (
          <span className="text-[var(--text-muted)]">
            Bayesian bucket stats &amp; credible intervals attach automatically once a signal forms.
          </span>
        )}
      </div>
    </Card>
  )
}
