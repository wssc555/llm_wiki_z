import { preprocessFile } from "@/commands/fs"
import { MAX_USER_CONCURRENCY, MIN_USER_CONCURRENCY } from "@/lib/concurrency-limits"

export const MIN_PARSING_CONCURRENCY = MIN_USER_CONCURRENCY
export const MAX_PARSING_CONCURRENCY = MAX_USER_CONCURRENCY
/**
 * Upper bound for one extractor request; kept below the old ~100s retry
 * horizon so a still-running parse surfaces as its own failure instead of
 * being mistaken for lease contention. The server may keep cleaning up after
 * the client aborts.
 */
export const DEFAULT_PREPROCESS_TIMEOUT_MS = 90_000

const PREPROCESSABLE_EXTENSIONS: Record<string, true> = {
  pdf: true, org: true, doc: true, docx: true, docm: true, ppt: true, pps: true,
  pot: true, pptx: true, pptm: true, ppsx: true, ppsm: true, xls: true, xlsx: true,
  xlsm: true, xlsb: true, odt: true, odp: true, ods: true, rtf: true, epub: true,
  mobi: true,
}

export function normalizeParsingConcurrency(value: number): number {
  if (!Number.isFinite(value)) return MIN_PARSING_CONCURRENCY
  return Math.max(
    MIN_PARSING_CONCURRENCY,
    Math.min(MAX_PARSING_CONCURRENCY, Math.floor(value)),
  )
}

/** Plain text formats need no extraction pass; reading them is already cheap. */
export function needsSourcePreprocessing(path: string): boolean {
  const fileName = path.replace(/\\/g, "/").split("/").pop() ?? ""
  const dot = fileName.lastIndexOf(".")
  if (dot < 0) return false
  return PREPROCESSABLE_EXTENSIONS[fileName.slice(dot + 1).toLowerCase()] === true
}

export interface PreprocessSourceOptions {
  timeoutMs?: number
  signal?: AbortSignal
  /** Called for every per-file failure; preprocessSourceFiles itself still resolves. */
  onFailure?: (path: string, error: unknown) => void
}

interface WaitingParser {
  limit: number
  resolve: () => void
}

let activeParsers = 0
const waitingParsers: WaitingParser[] = []

function drainWaitingParsers(): void {
  while (waitingParsers.length > 0 && activeParsers < waitingParsers[0].limit) {
    const waiter = waitingParsers.shift()
    if (!waiter) return
    activeParsers += 1
    waiter.resolve()
  }
}

async function acquireParser(limit: number, signal?: AbortSignal): Promise<() => void> {
  let resolve!: () => void
  const promise = new Promise<void>((done) => { resolve = done })
  const waiter: WaitingParser = { limit, resolve }
  waitingParsers.push(waiter)
  drainWaitingParsers()
  let aborted = signal?.aborted ?? false
  const onAbort = () => { aborted = true; resolve() }
  signal?.addEventListener("abort", onAbort, { once: true })
  try {
    await promise
  } finally {
    signal?.removeEventListener("abort", onAbort)
  }
  if (aborted) {
    // Not granted yet: withdraw the reservation so a later drain does not
    // hand out a slot nobody will release.
    const index = waitingParsers.indexOf(waiter)
    if (index >= 0) {
      waitingParsers.splice(index, 1)
      return () => {}
    }
    // Granted before the abort fired: return the real release so the
    // caller's finally frees the slot it was handed.
  }
  let released = false
  return () => {
    if (released) return
    released = true
    activeParsers -= 1
    drainWaitingParsers()
  }
}

/**
 * Pre-extract source text with bounded concurrency inside the ingest task.
 * Individual extractor failures are reported through `onFailure`; callers
 * decide whether they are visible task failures or non-fatal warnings.
 */
export async function preprocessSourceFiles(
  paths: readonly string[],
  concurrency: number,
  options: PreprocessSourceOptions = {},
): Promise<void> {
  const uniquePaths = [...new Set(paths)].filter(needsSourcePreprocessing)
  if (uniquePaths.length === 0) return
  const limit = normalizeParsingConcurrency(concurrency)
  const timeoutMs = options.timeoutMs ?? DEFAULT_PREPROCESS_TIMEOUT_MS

  await Promise.all(uniquePaths.map(async (path) => {
    if (options.signal?.aborted) return
    const release = await acquireParser(limit, options.signal)
    try {
      if (options.signal?.aborted) return
      // Combine caller abort with the per-request deadline; either releases the
      // worker slot and surfaces a timeout/cancel to the task pipeline.
      const timeout = AbortSignal.timeout(timeoutMs)
      const signal = options.signal ? AbortSignal.any([options.signal, timeout]) : timeout
      try {
        await preprocessFile(path, { timeoutMs, signal })
      } catch (err) {
        if (options.signal?.aborted) return
        const error = err instanceof Error ? err : new Error(String(err))
        options.onFailure?.(path, error)
        console.warn(
          `[source-preprocess] failed to pre-process "${path}"; ingest will retry when reading it:`,
          error.message,
        )
      }
    } finally {
      release()
    }
  }))
}
