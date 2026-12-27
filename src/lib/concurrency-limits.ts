import { DEFAULT_REVIEW_REBUILD_CONCURRENCY } from "./concurrency-defaults"

export const MIN_USER_CONCURRENCY = 1
export const MAX_USER_CONCURRENCY = 64
export const MAX_REVIEW_REBUILD_CONCURRENCY = 8

export function clampUserConcurrency(value: number, fallback = MIN_USER_CONCURRENCY): number {
  const resolved = Number.isFinite(value) ? Math.floor(value) : Math.floor(fallback)
  return Math.max(
    MIN_USER_CONCURRENCY,
    Math.min(MAX_USER_CONCURRENCY, resolved),
  )
}

export function clampReviewRebuildConcurrency(
  value: number,
  fallback = DEFAULT_REVIEW_REBUILD_CONCURRENCY,
): number {
  const resolved = Number.isFinite(value) ? Math.floor(value) : Math.floor(fallback)
  return Math.max(1, Math.min(MAX_REVIEW_REBUILD_CONCURRENCY, resolved))
}
