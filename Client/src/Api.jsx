/**
 * Complete Trade Auto - Phase 1 Signal-Only API Client & Response Normalizers
 */

const BASE =
  import.meta.env.VITE_API_BASE ||
  (typeof window !== 'undefined' && window.location.hostname === 'localhost'
    ? 'http://localhost:8000'
    : 'https://complete-trade-auto-eth-backend.onrender.com')

export const API = BASE.replace(/\/$/, '')

let _loggedIndicatorIssue = false

/**
 * Sanitize indicator reading: ADX/ATR/RSI <= 0 or missing are normalized to null
 * so UI renders "—" + warning instead of misleading 0.0.
 */
function sanitizeIndicator(val) {
  if (val === null || val === undefined || val === '') return null
  const n = Number(val)
  if (!Number.isFinite(n) || n <= 0) return null
  return n
}

/**
 * Normalize /status response so missing or zero indicators are explicit nulls with cause metadata.
 */
export function normalizeStatusResponse(raw) {
  if (!raw || typeof raw !== 'object') return raw
  const diag = { ...(raw.diagnostic || {}) }
  const rawAdx = diag.adx ?? raw.smc?.details?.adx
  const rawAtr = diag.atr ?? raw.smc?.details?.atr
  const rawRsi = diag.rsi ?? raw.smc?.details?.rsi

  const adx = sanitizeIndicator(rawAdx)
  const atr = sanitizeIndicator(rawAtr)
  const rsi = sanitizeIndicator(rawRsi)

  const missingList = []
  if (adx === null) missingList.push('ADX')
  if (atr === null) missingList.push('ATR')
  if (rsi === null && rawRsi !== undefined) missingList.push('RSI')

  let warningCause = null
  if (missingList.length > 0) {
    if (!raw.diagnostic || Object.keys(raw.diagnostic).length === 0) {
      warningCause = 'No signal engine cycle completed yet'
    } else if (raw.diagnostic.adx === undefined || raw.diagnostic.atr === undefined) {
      warningCause = 'Backend last_diagnostic omits ADX/ATR outside active-signal tracking'
    } else {
      warningCause = `Zero or invalid indicator payload (${missingList.join(', ')})`
    }
    if (!_loggedIndicatorIssue) {
      _loggedIndicatorIssue = true
      console.warn('[SignalEngine Data Quality]', warningCause, { rawDiagnostic: raw.diagnostic })
    }
  }

  return {
    ...raw,
    diagnostic: {
      ...diag,
      adx,
      atr,
      rsi,
      indicator_unavailable_reason: warningCause,
    },
  }
}

export function wsURL() {
  const u = new URL(API)
  u.protocol = u.protocol === 'https:' ? 'wss:' : 'ws:'
  u.pathname = '/ws'
  u.search = ''
  return u.toString()
}

export async function fetchJSON(path, options = {}) {
  const r = await fetch(`${API}${path}`, options)
  if (!r.ok) {
    let errMsg = `${path} ${r.status}`
    try {
      const data = await r.json()
      if (data?.detail) errMsg = data.detail
      else if (data?.error) errMsg = typeof data.error === 'string' ? data.error : JSON.stringify(data.error)
    } catch {
      // ignore non-JSON body
    }
    throw new Error(errMsg)
  }
  return r.json()
}

export async function postJSON(path, body = null) {
  const headers = {}
  let bodyStr
  if (body !== null && body !== undefined) {
    headers['Content-Type'] = 'application/json'
    bodyStr = JSON.stringify(body)
  }
  return fetchJSON(path, {
    method: 'POST',
    headers,
    body: bodyStr,
  })
}

export const getStatus = async () => normalizeStatusResponse(await fetchJSON('/status'))
export const getConfig = () => fetchJSON('/config')
export const getSymbols = () => fetchJSON('/symbols')
export const getSignals = (limit = 100) => fetchJSON(`/signals?limit=${limit}`)
export const getSignalStats = () => fetchJSON('/signals/stats')
export const getBucketStats = () => fetchJSON('/stats/buckets')
export const getLastDecision = () => fetchJSON('/debug/last-decision')
export const scanSignals = () => postJSON('/signals/scan')
export const testTelegram = (msg) =>
  postJSON(`/test-telegram${msg ? `?message=${encodeURIComponent(msg)}` : ''}`)

export const getLatestBacktest = () => fetchJSON('/backtest/latest')
export const runBacktest = (params = {}) => {
  const qs = new URLSearchParams()
  if (params.entry_order_type) qs.set('entry_order_type', params.entry_order_type)
  if (params.max_cost_r !== undefined && params.max_cost_r !== null && params.max_cost_r !== '') {
    qs.set('max_cost_r', String(params.max_cost_r))
  }
  if (params.timeframe) qs.set('timeframe', params.timeframe)
  if (params.limit) qs.set('limit', String(params.limit))
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return fetchJSON(`/backtest${suffix}`)
}

export const getAIAnalysis = () => fetchJSON('/ai-analysis')
export const generateAIAnalysis = (sendNotifications = false) =>
  postJSON(`/ai-analysis/generate?send_notifications=${Boolean(sendNotifications)}`)

const api = {
  API,
  wsURL,
  fetchJSON,
  postJSON,
  normalizeStatusResponse,
  getStatus,
  getConfig,
  getSymbols,
  getSignals,
  getSignalStats,
  getBucketStats,
  getLastDecision,
  scanSignals,
  testTelegram,
  getLatestBacktest,
  runBacktest,
  getAIAnalysis,
  generateAIAnalysis,
}

export default api
