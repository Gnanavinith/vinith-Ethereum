import { useMemo, useState } from 'react'
import {
  ResponsiveContainer, AreaChart, Area, BarChart, Bar, Cell,
  XAxis, YAxis, CartesianGrid, Tooltip, ReferenceLine,
} from 'recharts'
import Badge from './ui/Badge.jsx'
import Card from './ui/Card.jsx'
import EmptyState from './ui/EmptyState.jsx'
import ChartCard from './ChartCard.jsx'
import FilterBar from './FilterBar.jsx'
import Select from './Select.jsx'
import { directionMeta, downloadCSV, fmtPct, money } from '../utils/formatters.js'

const AXIS = { fontSize: 10, fontFamily: 'JetBrains Mono, monospace', fill: 'var(--text-muted)' }
const TIP = { background: 'var(--surface)', fontFamily: 'JetBrains Mono, monospace', fontSize: 11, border: '1px solid var(--border)', borderRadius: 8 }

export default function BacktestPanel({ backtest, loading, onRun }) {
  const [tf, setTf] = useState('15m')
  const [entryType, setEntryType] = useState('market')
  const [maxCostR, setMaxCostR] = useState('')
  const [limitBars, setLimitBars] = useState('500')
  const [bdTab, setBdTab] = useState('setup_type')

  const [btSide, setBtSide] = useState('all')
  const [btResult, setBtResult] = useState('all')
  const [btReason, setBtReason] = useState('all')
  const [btSort, setBtSort] = useState('order')

  const btTrades = useMemo(() => backtest?.trades ?? [], [backtest])

  const btCurve = useMemo(() => {
    if (!backtest) return []
    const start = Number(backtest.initial_equity ?? 10000)
    let eq = start
    let peak = start
    const out = [{ n: 0, equity: +start.toFixed(2), dd: 0 }]
    btTrades.forEach((t, i) => {
      eq += Number(t.net_pnl || 0)
      peak = Math.max(peak, eq)
      out.push({ n: i + 1, equity: +eq.toFixed(2), dd: +(((eq - peak) / peak) * 100).toFixed(2) })
    })
    return out
  }, [backtest, btTrades])

  const btPnlBars = useMemo(
    () => btTrades.map((t, i) => ({ n: i + 1, pnl: Number(t.net_pnl || 0) })),
    [btTrades]
  )

  const btReasons = useMemo(() => [...new Set(btTrades.map((t) => t.exit_reason).filter(Boolean))], [btTrades])

  const btRows = useMemo(() => {
    let rows = btTrades.map((t, i) => ({ ...t, _i: i + 1 }))
    if (btSide !== 'all') rows = rows.filter((t) => t.side === btSide)
    if (btResult === 'win') rows = rows.filter((t) => Number(t.net_pnl) > 0)
    if (btResult === 'loss') rows = rows.filter((t) => Number(t.net_pnl) <= 0)
    if (btReason !== 'all') rows = rows.filter((t) => t.exit_reason === btReason)
    if (btSort === 'best') rows.sort((a, b) => b.net_pnl - a.net_pnl)
    if (btSort === 'worst') rows.sort((a, b) => a.net_pnl - b.net_pnl)
    if (btSort === 'latest') rows.sort((a, b) => b._i - a._i)
    return rows
  }, [btTrades, btSide, btResult, btReason, btSort])

  const clearBtFilters = () => {
    setBtSide('all')
    setBtResult('all')
    setBtReason('all')
    setBtSort('order')
  }

  const breakdowns = backtest?.breakdowns || {}
  const activeBd = Object.entries(breakdowns[bdTab] || {})
  const costDiag = backtest?.cost_diagnostics || null
  const flatReasons = Object.entries(backtest?.flat_reasons_count || {}).slice(0, 6)
  const ci95 = backtest?.expectancy_ci_95 || [0, 0]
  const lowSample = Number(backtest?.total_trades || 0) < 30

  return (
    <Card className="space-y-5">
      <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-4 border-b border-[var(--border)] pb-4">
        <div>
          <h2 className="text-[1.25rem] font-semibold text-[var(--text)]">Walk-Forward Backtester</h2>
          <p className="text-[0.75rem] text-[var(--text-muted)] mt-0.5">
            Zero-lookahead replay on historical Delta ETHUSD candles with fees &amp; slippage
          </p>
        </div>

        <div className="grid grid-cols-2 sm:flex sm:flex-wrap items-end gap-2.5">
          <Select
            label="Timeframe"
            value={tf}
            onChange={setTf}
            options={[{ value: '15m', label: '15m (1H/4H)' }, { value: '1h', label: '1H (4H Bias)' }]}
          />
          <Select
            label="Entry"
            value={entryType}
            onChange={setEntryType}
            options={[{ value: 'market', label: 'Market' }, { value: 'limit', label: 'Limit Mid' }]}
          />
          <Select
            label="Cost Cap"
            value={maxCostR}
            onChange={setMaxCostR}
            options={[
              { value: '', label: 'Off (Baseline)' },
              { value: '0.15', label: '0.15R Cap' },
              { value: '0.25', label: '0.25R Cap' },
            ]}
          />
          <Select
            label="Bars"
            value={limitBars}
            onChange={setLimitBars}
            options={[
              { value: '500', label: '500 bars' },
              { value: '1000', label: '1,000 bars' },
              { value: '1500', label: '1,500 bars' },
            ]}
          />
          <button
            type="button"
            onClick={() =>
              onRun({
                timeframe: tf,
                entry_order_type: entryType,
                max_cost_r: maxCostR === '' ? undefined : Number(maxCostR),
                limit: Number(limitBars),
              })
            }
            disabled={loading}
            className="col-span-2 sm:col-span-1 min-h-[44px] rounded-[8px] bg-[var(--primary)] text-[var(--primary-fg)] text-[0.875rem] font-medium px-4 py-2 hover:opacity-90 disabled:opacity-50 cursor-pointer"
          >
            {loading ? 'Running…' : 'Run Backtest'}
          </button>
        </div>
      </div>

      {!backtest ? (
        <EmptyState
          title="Backtest ready"
          description='Choose timeframe, entry mode, and cost cap above, then click "Run Backtest" to evaluate expectancy and drawdown.'
        />
      ) : backtest.error ? (
        <div className="rounded-[8px] border border-[var(--short)]/35 bg-[var(--short-bg)] text-[var(--short-text)] p-3 text-[0.875rem]">
          Backtest Error: {backtest.error}
        </div>
      ) : (
        <div className="space-y-5 font-mono text-[0.75rem] tabular-nums">
          {lowSample && (
            <div className="rounded-[8px] border border-[var(--warn)]/35 bg-[var(--warn-bg)] text-[var(--warn-text)] px-3 py-2 flex flex-wrap items-center gap-2 font-sans text-[0.875rem]">
              <Badge tone="warn">insufficient data</Badge>
              <span>
                Only {backtest.total_trades} resolved trades in this window (&lt; 30). Interpret win rate &amp; expectancy with 95% CI [{Number(ci95[0]).toFixed(2)}R, {Number(ci95[1]).toFixed(2)}R].
              </span>
            </div>
          )}

          <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3">
            <div className="rounded-[8px] bg-[var(--surface-2)] p-3 border border-[var(--border)]">
              <div className="text-[var(--text-muted)]">Net R (Gross)</div>
              <div className={`text-[1rem] font-semibold mt-1 ${Number(backtest.net_r) >= 0 ? 'text-[var(--long-text)]' : 'text-[var(--short-text)]'}`}>
                {Number(backtest.net_r) >= 0 ? '+' : ''}{Number(backtest.net_r ?? 0).toFixed(2)}R
              </div>
              <div className="text-[var(--text-muted)] mt-0.5">Gross {Number(backtest.gross_net_r ?? 0).toFixed(2)}R</div>
            </div>

            <div className="rounded-[8px] bg-[var(--surface-2)] p-3 border border-[var(--border)]">
              <div className="text-[var(--text-muted)]">Expectancy (95% CI)</div>
              <div className={`text-[1rem] font-semibold mt-1 ${Number(backtest.expectancy) >= 0 ? 'text-[var(--long-text)]' : 'text-[var(--short-text)]'}`}>
                {Number(backtest.expectancy) >= 0 ? '+' : ''}{Number(backtest.expectancy ?? 0).toFixed(3)}R
              </div>
              <div className="text-[var(--text-muted)] mt-0.5">[{Number(ci95[0]).toFixed(2)}, {Number(ci95[1]).toFixed(2)}]</div>
            </div>

            <div className="rounded-[8px] bg-[var(--surface-2)] p-3 border border-[var(--border)]">
              <div className="text-[var(--text-muted)]">Trades &amp; Fill Rate</div>
              <div className="text-[1rem] font-semibold text-[var(--text)] mt-1">{backtest.total_trades} / {backtest.total_signals}</div>
              <div className="text-[var(--text-muted)] mt-0.5">
                Fill {fmtPct(backtest.fill_rate_pct)} · AdvSel {fmtPct(backtest.adverse_selection_pct)}
              </div>
            </div>

            <div className="rounded-[8px] bg-[var(--surface-2)] p-3 border border-[var(--border)]">
              <div className="text-[var(--text-muted)]">Win Rate &amp; PF</div>
              <div className="text-[1rem] font-semibold text-[var(--text)] mt-1">
                {lowSample ? `n=${backtest.total_trades} (${fmtPct(backtest.win_rate_pct)})` : fmtPct(backtest.win_rate_pct)}
              </div>
              <div className="text-[var(--text-muted)] mt-0.5">PF {backtest.profit_factor} ({backtest.wins}W/{backtest.losses}L)</div>
            </div>

            <div className="rounded-[8px] bg-[var(--surface-2)] p-3 border border-[var(--border)]">
              <div className="text-[var(--text-muted)]">Max Drawdown</div>
              <div className="text-[1rem] font-semibold mt-1 text-[var(--short-text)]">{Number(backtest.max_drawdown_r ?? 0).toFixed(2)}R</div>
              <div className="text-[var(--text-muted)] mt-0.5">{fmtPct(backtest.max_drawdown_pct)} equity</div>
            </div>

            <div className="rounded-[8px] bg-[var(--surface-2)] p-3 border border-[var(--border)]">
              <div className="text-[var(--text-muted)]">Net PnL ($10k Ref)</div>
              <div className={`text-[1rem] font-semibold mt-1 ${Number(backtest.net_pnl) >= 0 ? 'text-[var(--long-text)]' : 'text-[var(--short-text)]'}`}>
                {money(backtest.net_pnl)}
              </div>
              <div className="text-[var(--text-muted)] mt-0.5">{backtest.return_pct}% return</div>
            </div>
          </div>

          {btTrades.length > 0 && (
            <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
              <ChartCard title="Equity Curve" subtitle="Simulated $10k reference account">
                <ResponsiveContainer width="100%" height="100%">
                  <AreaChart data={btCurve} margin={{ top: 5, right: 10, left: 0, bottom: 0 }}>
                    <CartesianGrid stroke="var(--border)" strokeDasharray="3 3" />
                    <XAxis dataKey="n" tick={AXIS} />
                    <YAxis domain={['auto', 'auto']} tick={AXIS} width={60} />
                    <Tooltip contentStyle={TIP} formatter={(v) => [money(v), 'Equity']} labelFormatter={(l) => `After trade ${l}`} />
                    <Area type="monotone" dataKey="equity" stroke="var(--primary)" fill="var(--primary)" fillOpacity={0.12} strokeWidth={1.75} isAnimationActive={false} />
                  </AreaChart>
                </ResponsiveContainer>
              </ChartCard>

              <ChartCard title="Drawdown Curve" subtitle="Percent below equity peak">
                <ResponsiveContainer width="100%" height="100%">
                  <AreaChart data={btCurve} margin={{ top: 5, right: 10, left: 0, bottom: 0 }}>
                    <CartesianGrid stroke="var(--border)" strokeDasharray="3 3" />
                    <XAxis dataKey="n" tick={AXIS} />
                    <YAxis tick={AXIS} width={45} tickFormatter={(v) => `${v}%`} />
                    <Tooltip contentStyle={TIP} formatter={(v) => [`${v}%`, 'Drawdown']} labelFormatter={(l) => `After trade ${l}`} />
                    <Area type="monotone" dataKey="dd" stroke="var(--short)" fill="var(--short)" fillOpacity={0.14} strokeWidth={1.75} isAnimationActive={false} />
                  </AreaChart>
                </ResponsiveContainer>
              </ChartCard>

              <ChartCard title="PnL per Trade" subtitle="Net realized trade outcome">
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={btPnlBars} margin={{ top: 5, right: 10, left: 0, bottom: 0 }}>
                    <CartesianGrid stroke="var(--border)" strokeDasharray="3 3" />
                    <XAxis dataKey="n" tick={AXIS} />
                    <YAxis tick={AXIS} width={50} />
                    <Tooltip contentStyle={TIP} formatter={(v) => [money(v), 'PnL']} labelFormatter={(l) => `Trade ${l}`} />
                    <ReferenceLine y={0} stroke="var(--text-muted)" />
                    <Bar dataKey="pnl" isAnimationActive={false}>
                      {btPnlBars.map((d, i) => <Cell key={i} fill={d.pnl >= 0 ? 'var(--long)' : 'var(--short)'} />)}
                    </Bar>
                  </BarChart>
                </ResponsiveContainer>
              </ChartCard>
            </div>
          )}

          {(costDiag || flatReasons.length > 0) && (
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
              {costDiag && (
                <div className="rounded-[12px] border border-[var(--border)] bg-[var(--surface-2)] p-4 space-y-2">
                  <div className="font-sans text-[0.75rem] font-semibold text-[var(--text-muted)] uppercase tracking-wider">
                    Stop Width &amp; Round-Trip Cost Drag ({costDiag.n_signals} signals)
                  </div>
                  <div className="grid grid-cols-2 gap-2">
                    <div>Stop Median: <b>{costDiag.stop_pct?.median}%</b> ({costDiag.stop_atr?.median} ATR)</div>
                    <div>Mkt Cost Mean: <b>{costDiag.market_rt_cost_r?.mean}R</b></div>
                    <div>Limit+SL Mean: <b>{costDiag.limit_sl_rt_cost_r?.mean}R</b></div>
                    <div>Cost &gt; 0.25R: <b>{costDiag.market_rt_cost_r?.gt_0_25R_pct}%</b> (Mkt)</div>
                  </div>
                </div>
              )}
              {flatReasons.length > 0 && (
                <div className="rounded-[12px] border border-[var(--border)] bg-[var(--surface-2)] p-4 space-y-2">
                  <div className="font-sans text-[0.75rem] font-semibold text-[var(--text-muted)] uppercase tracking-wider">
                    Top Scanner Flat / Filter Reasons
                  </div>
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-1">
                    {flatReasons.map(([k, v]) => (
                      <div key={k} className="flex justify-between gap-2">
                        <span className="text-[var(--text-muted)] break-words">{k}</span>
                        <b>{v}</b>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          )}

          {activeBd.length > 0 && (
            <div className="space-y-2.5">
              <div className="flex flex-wrap gap-1.5">
                {[
                  ['setup_type', 'By Setup'],
                  ['session', 'By Session'],
                  ['regime', 'By Regime'],
                  ['htf_bias', 'By HTF Bias'],
                  ['hour_of_day', 'By Hour UTC'],
                ].map(([key, label]) => (
                  <button
                    key={key}
                    type="button"
                    onClick={() => setBdTab(key)}
                    className={`min-h-[44px] rounded-[8px] px-3 py-2 text-[0.75rem] font-sans font-medium border cursor-pointer ${
                      bdTab === key
                        ? 'bg-[var(--primary)] text-[var(--primary-fg)] border-[var(--primary)]'
                        : 'bg-[var(--surface-2)] text-[var(--text-muted)] border-[var(--border)] hover:text-[var(--text)]'
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>
              <div className="overflow-x-auto rounded-[12px] border border-[var(--border)]">
                <table className="w-full text-left min-w-[560px]">
                  <thead className="bg-[var(--surface-2)] border-b border-[var(--border)] text-[var(--text-muted)]">
                    <tr>
                      <th className="p-3 font-medium">Bucket</th>
                      <th className="p-3 font-medium text-right">Sigs</th>
                      <th className="p-3 font-medium text-right">Resolved</th>
                      <th className="p-3 font-medium text-right">WR%</th>
                      <th className="p-3 font-medium text-right">Avg R</th>
                      <th className="p-3 font-medium text-right">Net R</th>
                      <th className="p-3 font-medium text-right">PF</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--border)]">
                    {activeBd.map(([k, st]) => (
                      <tr key={k} className="hover:bg-[var(--surface-2)]/60">
                        <td className="p-3 font-sans font-medium flex items-center gap-2">
                          <span>{k}</span>
                          {st.resolved < 30 && <Badge tone="warn">n&lt;30</Badge>}
                        </td>
                        <td className="p-3 text-right text-[var(--text-muted)]">{st.signals}</td>
                        <td className="p-3 text-right">{st.resolved}</td>
                        <td className="p-3 text-right">{st.win_rate_pct}%</td>
                        <td className={`p-3 text-right ${st.avg_r >= 0 ? 'text-[var(--long-text)]' : 'text-[var(--short-text)]'}`}>{st.avg_r}R</td>
                        <td className={`p-3 text-right font-semibold ${st.net_r >= 0 ? 'text-[var(--long-text)]' : 'text-[var(--short-text)]'}`}>{st.net_r}R</td>
                        <td className="p-3 text-right">{st.profit_factor}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {btTrades.length > 0 && (
            <div className="space-y-3">
              <FilterBar
                shown={btRows.length}
                total={btTrades.length}
                onClear={clearBtFilters}
                onExport={() => downloadCSV('backtest-trades.csv', btRows.map(({ _i, ...r }) => ({ trade: _i, ...r })))}
              >
                <Select label="Side" value={btSide} onChange={setBtSide} options={[
                  { value: 'all', label: 'All' }, { value: 'long', label: 'Long' }, { value: 'short', label: 'Short' },
                ]} />
                <Select label="Result" value={btResult} onChange={setBtResult} options={[
                  { value: 'all', label: 'All' }, { value: 'win', label: 'Wins' }, { value: 'loss', label: 'Losses' },
                ]} />
                <Select label="Exit reason" value={btReason} onChange={setBtReason} options={[
                  { value: 'all', label: 'All' }, ...btReasons.map((r) => ({ value: r, label: r })),
                ]} />
                <Select label="Sort" value={btSort} onChange={setBtSort} options={[
                  { value: 'order', label: 'Oldest first' }, { value: 'latest', label: 'Latest first' },
                  { value: 'best', label: 'Best PnL' }, { value: 'worst', label: 'Worst PnL' },
                ]} />
              </FilterBar>

              {/* Mobile trade cards */}
              <div className="md:hidden space-y-2">
                {btRows.map((t) => {
                  const dir = directionMeta(t.side)
                  return (
                    <div key={t._i} className="rounded-[12px] border border-[var(--border)] bg-[var(--surface-2)]/60 p-3 space-y-1.5">
                      <div className="flex items-center justify-between">
                        <span className={`font-semibold ${dir.textClass}`}>{dir.label}</span>
                        <span className={`font-semibold ${Number(t.realized_r) >= 0 ? 'text-[var(--long-text)]' : 'text-[var(--short-text)]'}`}>
                          {Number(t.realized_r) >= 0 ? '✓ +' : '✕ '}{Number(t.realized_r ?? 0).toFixed(2)}R
                        </span>
                      </div>
                      <div className="flex justify-between text-[var(--text-muted)]">
                        <span>{t.setup_type || '—'} · {t.session || '—'}</span>
                        <span>{t.exit_reason}</span>
                      </div>
                      <div className="flex justify-between pt-1 border-t border-[var(--border)]">
                        <span>{money(t.entry_price)} → {money(t.exit_price)}</span>
                        <span>{money(t.net_pnl)}</span>
                      </div>
                    </div>
                  )
                })}
              </div>

              {/* Desktop trade table */}
              <div className="hidden md:block overflow-x-auto max-h-[340px] overflow-y-auto rounded-[12px] border border-[var(--border)]">
                <table className="w-full text-left min-w-[680px]">
                  <thead className="bg-[var(--surface-2)] border-b border-[var(--border)] text-[var(--text-muted)] sticky top-0">
                    <tr>
                      <th className="p-2.5">#</th>
                      <th className="p-2.5">Side</th>
                      <th className="p-2.5">Setup</th>
                      <th className="p-2.5">Session</th>
                      <th className="p-2.5">Entry</th>
                      <th className="p-2.5">Exit</th>
                      <th className="p-2.5">Reason</th>
                      <th className="p-2.5">Net R</th>
                      <th className="p-2.5">Net PnL</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--border)]">
                    {btRows.map((t) => {
                      const dir = directionMeta(t.side)
                      return (
                        <tr key={t._i} className="hover:bg-[var(--surface-2)]/60">
                          <td className="p-2.5 text-[var(--text-muted)]">{t._i}</td>
                          <td className={`p-2.5 font-semibold ${dir.textClass}`}>{dir.label}</td>
                          <td className="p-2.5">{t.setup_type || '—'}</td>
                          <td className="p-2.5 text-[var(--text-muted)]">{t.session || '—'}</td>
                          <td className="p-2.5">{money(t.entry_price)}</td>
                          <td className="p-2.5">{money(t.exit_price)}</td>
                          <td className="p-2.5">{t.exit_reason}</td>
                          <td className={`p-2.5 font-semibold ${Number(t.realized_r) >= 0 ? 'text-[var(--long-text)]' : 'text-[var(--short-text)]'}`}>
                            {Number(t.realized_r) >= 0 ? '✓ +' : '✕ '}{Number(t.realized_r ?? 0).toFixed(2)}R
                          </td>
                          <td className={`p-2.5 font-medium ${t.net_pnl >= 0 ? 'text-[var(--long-text)]' : 'text-[var(--short-text)]'}`}>
                            {money(t.net_pnl)} ({Number(t.return_pct).toFixed(2)}%)
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>
      )}
    </Card>
  )
}
