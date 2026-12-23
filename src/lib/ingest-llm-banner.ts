/**
 * Legacy per-task banner written by the pre-worker browser queue when no
 * usable ingest model was configured. The worker now expresses that state
 * only at queue level (`blockedOnLlmConfig`), but old snapshots still carry
 * the text; this predicate lets the facade, core and dock recognize it.
 */
export const LLM_BLOCKED_BANNER = "LLM not configured — set an ingest model in Settings, then resume"

/** Matches the ingest banner only — never the dedup queue's
 *  "LLM not configured — set API key in Settings". */
export function isLlmBlockedError(error: string | null | undefined): boolean {
  if (!error) return false
  return error.includes("LLM not configured") && error.includes("set an ingest model")
}
