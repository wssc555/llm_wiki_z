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

const HOUR_MS = 3_600_000
const TREND_DAY_MS = 24 * HOUR_MS

/** Custom-range bucket ladder: smallest bucket giving at most 48 buckets. */
const CUSTOM_BUCKET_LADDER_MS = [
  60_000,
  300_000,
  900_000,
  HOUR_MS,
  7_200_000,
  6 * HOUR_MS,
  12 * HOUR_MS,
  TREND_DAY_MS,
] as const
const CUSTOM_TARGET_BUCKETS = 48
export const TREND_MAX_RANGE_MS = 366 * TREND_DAY_MS
export const TREND_MAX_BUCKETS = 2000

export function customTrendBucketMs(spanMs: number): number {
  for (const bucketMs of CUSTOM_BUCKET_LADDER_MS) {
    if (Math.ceil(spanMs / bucketMs) <= CUSTOM_TARGET_BUCKETS) return bucketMs
  }
  return TREND_DAY_MS
}

export type TrendRangeErrorReason =
  | "required"
  | "invalidDate"
  | "order"
  | "tooLong"
  | "tooManyBuckets"

export type TrendRangeValidation =
  | { ok: true; startMs: number; endMs: number; bucketMs: number }
  | { ok: false; reason: TrendRangeErrorReason }

/** Validate the custom start/end draft values before sending a request. */
export function validateTrendRangeInput(
  startValue: string,
  endValue: string,
): TrendRangeValidation {
  const startText = startValue.trim()
  const endText = endValue.trim()
  if (!startText || !endText) return { ok: false, reason: "required" }
  const startMs = parseLocalDateTimeInput(startText)
  const endMs = parseLocalDateTimeInput(endText)
  if (startMs === null || endMs === null) return { ok: false, reason: "invalidDate" }
  if (startMs >= endMs) return { ok: false, reason: "order" }
  const span = endMs - startMs
  if (span > TREND_MAX_RANGE_MS) return { ok: false, reason: "tooLong" }
  const bucketMs = customTrendBucketMs(span)
  if (Math.ceil(span / bucketMs) > TREND_MAX_BUCKETS) {
    return { ok: false, reason: "tooManyBuckets" }
  }
  return { ok: true, startMs, endMs, bucketMs }
}

const LOCAL_DATETIME_RE = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/

function padNumber(value: number, length = 2): string {
  return String(value).padStart(length, "0")
}

/** Format epoch milliseconds as a local ``YYYY-MM-DDTHH:mm`` input value. */
export function formatLocalDateTimeInput(ms: number): string {
  const date = new Date(ms)
  return (
    `${padNumber(date.getFullYear(), 4)}-${padNumber(date.getMonth() + 1)}-${padNumber(date.getDate())}` +
    `T${padNumber(date.getHours())}:${padNumber(date.getMinutes())}`
  )
}

/**
 * Parse a local ``YYYY-MM-DDTHH:mm`` input value to epoch milliseconds.
 * Returns null for malformed values, for wall times skipped by a DST
 * spring-forward (silently normalized by the browser), and for wall times
 * repeated at a DST fall-back (the browser would implicitly pick one).
 */
export function parseLocalDateTimeInput(value: string): number | null {
  const match = LOCAL_DATETIME_RE.exec(value.trim())
  if (!match) return null
  const year = Number(match[1])
  const month = Number(match[2])
  const day = Number(match[3])
  const hour = Number(match[4])
  const minute = Number(match[5])
  if (month < 1 || month > 12 || day < 1 || day > 31 || hour > 23 || minute > 59) {
    return null
  }
  const date = new Date(0)
  date.setFullYear(year, month - 1, day)
  date.setHours(hour, minute, 0, 0)
  const ms = date.getTime()
  if (!Number.isFinite(ms) || !Number.isSafeInteger(ms)) return null
  const normalized = formatLocalDateTimeInput(ms)
  if (normalized !== `${match[1]}-${match[2]}-${match[3]}T${match[4]}:${match[5]}`) {
    // The browser shifted the wall time (DST gap or invalid calendar date).
    return null
  }
  // A repeated local wall time maps to two instants; shifting by typical
  // offset deltas finds the second occurrence.
  for (let delta = -120; delta <= 120; delta += 15) {
    if (delta === 0) continue
    if (formatLocalDateTimeInput(ms + delta * 60_000) === normalized) return null
  }
  return ms
}

export type TrendTickMode = "datetime" | "date"

/** Zero-padded local tick label: ``MM-DD`` or ``MM-DD HH:mm`` (optional year). */
export function formatTrendTick(
  ms: number,
  mode: TrendTickMode,
  includeYear = false,
): string {
  const date = new Date(ms)
  const yearPrefix = includeYear ? `${padNumber(date.getFullYear(), 4)}-` : ""
  const datePart = `${yearPrefix}${padNumber(date.getMonth() + 1)}-${padNumber(date.getDate())}`
  if (mode === "date") return datePart
  return `${datePart} ${padNumber(date.getHours())}:${padNumber(date.getMinutes())}`
}

export function crossesLocalYear(startMs: number, endMs: number): boolean {
  return new Date(startMs).getFullYear() !== new Date(endMs).getFullYear()
}

/**
 * Bucket indices that receive an x-axis label. Large series are thinned to
 * roughly ``maxLabels`` while always keeping the first and last buckets.
 */
export function trendTickIndices(count: number, maxLabels = 16): number[] {
  if (count <= 0) return []
  if (count <= maxLabels) {
    return Array.from({ length: count }, (_, index) => index)
  }
  const step = Math.ceil(count / maxLabels)
  const indices: number[] = []
  for (let index = 0; index < count; index += step) indices.push(index)
  const last = count - 1
  const previous = indices[indices.length - 1]
  if (previous !== last) {
    if (last - previous < step) {
      indices[indices.length - 1] = last
    } else {
      indices.push(last)
    }
  }
  return indices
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
