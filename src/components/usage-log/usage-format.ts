/** Pure formatting helpers for the LLM usage log view. */

export interface UsageLogSummary {
  id: number
  started_at: string
  started_at_ms: number
  ended_at: string | null
  ended_at_ms?: number | null
  source: string
  provider: string
  model: string
  request_kind: string
  stream: number
  status: string
  duration_ms: number | null
  first_token_ms: number | null
  input_tokens: number | null
  output_tokens: number | null
  token_source: string
  error: string | null
}

export interface UsageLogDetailData extends UsageLogSummary {
  request_body: string | null
  response_body: string | null
  created_at: string
}

export interface UsageMetrics {
  rpm: number
  tpm: number
  requestsInWindow?: number
  tokensInWindow?: number
  windowMs?: number
  windowMinutes?: number
  metricScope?: string
  inFlight: number
  totalRequests: number
  totalTokens: number
  droppedCount: number
}

export interface UsageTimeseriesBucket {
  bucketStart: number
  requests: number
  tokens: number
}

export interface UsageTimeseriesResponse {
  ok: boolean
  bucketMs: number
  startMs: number
  endMs: number
  buckets: UsageTimeseriesBucket[]
}

export interface UsageLogsResponse {
  ok: boolean
  logs: UsageLogSummary[]
  total: number
  limit: number
  offset: number
}

/** Format normalized per-minute values (may be fractional for longer windows). */
export function formatMetricNumber(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "-"
  return value.toLocaleString("en-US", { maximumFractionDigits: 2 })
}

/** ``-`` when absent; ``ms`` under a second, one-decimal ``s`` above. */
export function formatDurationCell(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms)) return "-"
  if (ms < 1000) return `${Math.round(ms)} ms`
  return `${(ms / 1000).toFixed(1)} s`
}

/** Format a token count, prefixing ``~`` for estimated/mixed sources. */
export function formatTokens(
  value: number | null | undefined,
  tokenSource: string | null | undefined,
): string {
  if (value == null || !Number.isFinite(value)) return "-"
  const text = value.toLocaleString("en-US")
  if (tokenSource === "estimated" || tokenSource === "mixed") return `~${text}`
  return text
}

/** Render a UTC ISO timestamp in the browser's local timezone. */
export function formatLocalTime(iso: string | null | undefined): string {
  if (!iso) return "-"
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString()
}

/** Parse ``YYYY-MM-DD`` as local midnight → epoch milliseconds. */
export function localDayStartMs(value: string): number | null {
  const date = parseLocalDate(value)
  return date ? date.getTime() : null
}

/** Parse ``YYYY-MM-DD`` as local end-of-day (23:59:59.999) → epoch milliseconds. */
export function localDayEndMs(value: string): number | null {
  const date = parseLocalDate(value)
  if (!date) return null
  date.setHours(23, 59, 59, 999)
  return date.getTime()
}

function parseLocalDate(value: string): Date | null {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value.trim())
  if (!match) return null
  const year = Number(match[1])
  const month = Number(match[2])
  const day = Number(match[3])
  if (month < 1 || month > 12 || day < 1 || day > 31) return null
  const date = new Date(year, month - 1, day, 0, 0, 0, 0)
  return Number.isNaN(date.getTime()) ? null : date
}

function extractDeltaText(payload: unknown): string {
  if (!payload || typeof payload !== "object") return ""
  const record = payload as Record<string, unknown>
  const parts: string[] = []

  if (Array.isArray(record.choices)) {
    for (const choice of record.choices) {
      if (!choice || typeof choice !== "object") continue
      const item = choice as Record<string, unknown>
      const delta = item.delta as Record<string, unknown> | undefined
      if (delta && typeof delta.content === "string") parts.push(delta.content)
      if (typeof item.text === "string") parts.push(item.text)
    }
  }

  if (record.type === "content_block_delta") {
    const delta = record.delta as Record<string, unknown> | undefined
    if (delta && typeof delta.text === "string") parts.push(delta.text)
  }

  if (Array.isArray(record.candidates)) {
    for (const candidate of record.candidates) {
      if (!candidate || typeof candidate !== "object") continue
      const content = (candidate as Record<string, unknown>).content as
        | Record<string, unknown>
        | undefined
      const candidateParts = content?.parts
      if (Array.isArray(candidateParts)) {
        for (const part of candidateParts) {
          if (part && typeof part === "object") {
            const text = (part as Record<string, unknown>).text
            if (typeof text === "string") parts.push(text)
          }
        }
      }
    }
  }

  return parts.join("")
}

/**
 * Derive a readable response from the stored raw body: SSE delta frames are
 * concatenated into plain text; a JSON body is pretty-printed.
 */
export function buildFormattedResponse(raw: string | null | undefined): string {
  if (!raw) return ""
  const trimmed = raw.trim()
  if (!trimmed) return ""
  if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
    try {
      return JSON.stringify(JSON.parse(trimmed), null, 2)
    } catch {
      return raw
    }
  }
  const pieces: string[] = []
  let sawData = false
  for (const line of raw.split(/\r?\n/)) {
    const stripped = line.trim()
    if (!stripped.startsWith("data:")) continue
    const data = stripped.slice(5).trim()
    if (!data || data === "[DONE]") continue
    sawData = true
    try {
      const parsed = JSON.parse(data)
      const text = extractDeltaText(parsed)
      if (text) pieces.push(text)
    } catch {
      // Ignore malformed frames.
    }
  }
  return sawData ? pieces.join("") : raw
}

/** Pretty-print a stored request body when it is valid JSON. */
export function prettyJson(raw: string | null | undefined): string {
  if (!raw) return ""
  try {
    return JSON.stringify(JSON.parse(raw), null, 2)
  } catch {
    return raw
  }
}
