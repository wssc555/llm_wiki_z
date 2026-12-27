/**
 * Pure helpers for the global task dock.
 *
 * The dock lists tasks in ENQUEUE order — the queue array's own order — and
 * finished rows stay in place (green check + "done" tag) instead of being
 * sorted or grouped by status. Done rows live inside the queue itself (see
 * ingest-queue.ts), so no merging is needed here: display order IS the array.
 */
import { isLlmBlockedError } from "./ingest-llm-banner"

/** Inputs for {@link dockBadgeCount} — the summary fields that drive the
 *  minimized capsule. */
export interface DockBadgeSummary {
  pending: number
  processing: number
}

/**
 * Capsule badge count: pending + processing only. Failed/cancelled tasks
 * deliberately do NOT drive it — a dead queue must not look busy forever;
 * failures are seen by expanding the dock (design doc §2, 口径 2).
 */
export function dockBadgeCount(summary: DockBadgeSummary): number {
  return summary.pending + summary.processing
}

/**
 * Whole seconds until a task's backoff deadline (0 once it is due, null when
 * the task is not waiting on a retry). Guards against a negative countdown
 * showing "-1s" between the deadline passing and the scheduler waking up.
 */
export function retryCountdownSeconds(
  retryAt: number | undefined,
  now: number,
): number | null {
  if (!retryAt) return null
  return Math.max(0, Math.ceil((retryAt - now) / 1000))
}

/** Minimal shape of an activity entry. Declared structurally so this module
 *  stays free of store imports and remains trivially unit-testable. */
export interface DockActivityLike {
  type: string
  status: string
  title: string
  detail: string
}

/** Task statuses the dock renders. Mirrors `IngestTask["status"]`. */
export type DockTaskStatus = "pending" | "processing" | "done" | "failed" | "cancelled"

/**
 * Activity entries the dock tail renders. `ingest` entries are folded into
 * their queue row (progress inline, final state on the row itself), so a tail
 * row would duplicate the task (design doc 需求 1) and leave a ghost record
 * behind once it finishes (需求 2). `lint`/`query` entries have no queue row
 * and keep showing in the tail.
 */
export function dockTailActivity<T extends DockActivityLike>(items: readonly T[]): T[] {
  return items.filter((item) => item.type !== "ingest")
}

/**
 * Progress text of the running ingest activities, keyed by activity title —
 * which is the source file name the QueueRow matches on (`ingest.ts` sets
 * `title: fileName`). Newest entry wins for a duplicate title, matching the
 * activity list order (index 0 is the most recent).
 *
 * Accepted limitation (design doc §2 需求 1 prescribes title-based matching
 * and §6 forbids touching the activity store): two sources in different
 * folders sharing one basename both render the newest entry's step text.
 * Display-only and transient — it vanishes when either run finishes.
 */
export function ingestProgressByTitle(
  items: readonly DockActivityLike[],
): Map<string, string> {
  const progress = new Map<string, string>()
  for (const item of items) {
    if (item.type !== "ingest" || item.status !== "running") continue
    if (progress.has(item.title)) continue
    progress.set(item.title, item.detail)
  }
  return progress
}

/** How the unified rerun button presents itself for a task status. */
export type RerunState = "rerun" | "queued" | "running"

/**
 * `rerun` = clickable; `queued`/`running` = legacy greyed-out states.
 *
 * Since 需求 3 (`showsRowRerun`) stopped rendering the button on pending/
 * processing rows, the `queued`/`running` branches are unreachable in the UI.
 * They are retained deliberately: `task-dock-rows.test.ts` locks their status
 * mapping, and a future UI (e.g. a hover tooltip explaining why a row cannot
 * be rerun) may want them back. If you remove them, also drop the orphaned
 * `activity.rerunQueuedTitle` / `activity.rerunRunningTitle` keys from all
 * four i18n locales.
 */
export function rerunState(status: DockTaskStatus): RerunState {
  if (status === "pending") return "queued"
  if (status === "processing") return "running"
  return "rerun"
}

/** i18n key for the rerun button tooltip / aria-label. */
export function rerunTitleKey(status: DockTaskStatus): string {
  switch (rerunState(status)) {
    case "queued":
      return "activity.rerunQueuedTitle"
    case "running":
      return "activity.rerunRunningTitle"
    default:
      // Finished rows rerun destructively (wipe + re-extract), stopped rows
      // just rejoin the queue — two different promises, two different keys.
      return status === "done" ? "activity.rerunDoneTitle" : "activity.rerunTitle"
  }
}

/**
 * Row-level rerun visibility (design doc 需求 3).
 *
 * Only finished (`done`) rows render the circular-arrow button. Pending and
 * processing rows used to render it greyed out, which was pure visual noise —
 * `reingestTask` cannot act on a task that is already queued or running.
 * Failed/cancelled rows lose their single-row retry with this rule; they are
 * still recoverable through the batch "restart selected" action below, which
 * is exactly the state set it accepts.
 */
export function showsRowRerun(status: DockTaskStatus): boolean {
  return status === "done"
}

/**
 * Row-level detail button visibility (design doc 需求 2).
 *
 * Only a running task has a live chain to show — pending rows have not started
 * and finished rows carry their outcome in the row itself (plus the hover
 * tooltip).
 */
export function showsDetailButton(status: DockTaskStatus): boolean {
  return status === "processing"
}

/**
 * A single row is restartable when it is failed/cancelled, or pending with the
 * legacy LLM banner (the restart only clears that banner and keeps retry
 * budget). Pending rows with ordinary errors stay excluded so a restart cannot
 * bypass backoff.
 */
export function isRestartableRow(row: { status: DockTaskStatus; error?: string | null }): boolean {
  return row.status === "failed"
    || row.status === "cancelled"
    || (row.status === "pending" && isLlmBlockedError(row.error))
}

/**
 * Whether the batch bar offers "restart selected" (design doc 需求 4).
 *
 * `every`, not `some`: a selection that mixes a stopped task with a running
 * or plain queued one must hide the button, because `retryTasks` silently
 * skips the latter and the user would get a partial, unexplained restart. An
 * empty selection never shows it.
 *
 * A pending row carrying the stale "LLM not configured" banner IS restartable
 * though (ingest-queue's retryTasks revives it by clearing the banner), so it
 * counts as stopped here — from the user's perspective an error row is a
 * stopped row regardless of its underlying status.
 */
export function canRestartSelected(
  rows: ReadonlyArray<{ status: DockTaskStatus; error?: string | null }>,
): boolean {
  return rows.length > 0 && rows.every(isRestartableRow)
}

export function reviewRebuildItemCount(payload: unknown): number {
  if (
    typeof payload === "object"
    && payload !== null
    && !Array.isArray(payload)
    && "items" in payload
    && Array.isArray(payload.items)
  ) {
    return payload.items.length
  }
  return 0
}

export function reviewRebuildProgress(result: unknown): { done: number; total: number } | null {
  if (typeof result !== "object" || result === null || Array.isArray(result)) return null
  if (
    !("done" in result) || typeof result.done !== "number"
    || !("total" in result) || typeof result.total !== "number"
  ) {
    return null
  }
  return { done: result.done, total: result.total }
}

export interface DedupTaskInfo {
  slugs: string[]
  canonicalSlug: string
}

export function dedupTaskInfo(payload: unknown): DedupTaskInfo | null {
  if (
    typeof payload !== "object"
    || payload === null
    || Array.isArray(payload)
    || !("group" in payload)
    || !("canonicalSlug" in payload)
    || typeof payload.canonicalSlug !== "string"
  ) {
    return null
  }
  const group = payload.group
  if (
    typeof group !== "object"
    || group === null
    || Array.isArray(group)
    || !("slugs" in group)
    || !Array.isArray(group.slugs)
  ) {
    return null
  }
  const slugs = group.slugs.filter((slug): slug is string => typeof slug === "string")
  return { slugs, canonicalSlug: payload.canonicalSlug }
}

/** Dialog message for a restart action: nothing to restart, still blocked on
 *  LLM config, or the number of rows requeued. `scope` picks the wording for
 *  "nothing restarted": a selection that has nothing restartable in it, or a
 *  whole queue with no stopped rows left. */
export function retryFeedbackKey(
  requeued: number,
  blockedOnLlmConfig: boolean,
  scope: "all" | "selected",
): "activity.retryNone" | "activity.retryNoneAll" | "activity.retryBlockedByLlm" | "activity.retryRequeued" {
  if (requeued === 0) return scope === "all" ? "activity.retryNoneAll" : "activity.retryNone"
  if (blockedOnLlmConfig) return "activity.retryBlockedByLlm"
  return "activity.retryRequeued"
}

/**
 * Runs a restart action and always reports its outcome. The count comes from
 * the facade synchronously (commands are accepted without a worker receipt),
 * so feedback never depends on the worker being online.
 */
export async function restartWithFeedback(deps: {
  restart: () => Promise<number>
  blockedOnLlmConfig: () => boolean
  scope: "all" | "selected"
  alert: (message: string) => unknown
  t: (key: string, options?: Record<string, unknown>) => string
}): Promise<number> {
  const requeued = await deps.restart()
  const key = retryFeedbackKey(requeued, deps.blockedOnLlmConfig(), deps.scope)
  deps.alert(deps.t(key, { count: requeued }))
  return requeued
}
