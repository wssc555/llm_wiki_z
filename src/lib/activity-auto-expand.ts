/**
 * Pure decision logic for the ActivityPanel auto-expand behavior.
 *
 * Bug being fixed: the panel used to force itself open on every queue tick
 * while extraction was running (`hasQueue && !expanded` → setExpanded(true)),
 * which made the header collapse chevron impossible to use — the manual
 * collapse was instantly overridden.
 *
 * Model:
 * - "Work" = unfinished work only: pending/processing ingest-queue tasks +
 *   file-sync backlog (+1 for a sync error). Retained failed/cancelled
 *   ingest tasks do NOT count — they would keep workCount > 0 forever and
 *   the drain-reset below could never fire.
 * - `seenWork` ratchets to the highest work count already announced; work
 *   shrinking (tasks removed/completed-and-cleared) never re-triggers.
 * - Manual collapse arms a latch with the current work count as watermark.
 *   While latched, progress of already-seen work (task transitions, a new
 *   task starting to run, queue ticking) never re-opens the panel.
 * - The latch releases when genuinely NEW work arrives beyond the watermark
 *   (panel pops open again) or when everything drains (state reset).
 * - Manual expand clears the latch.
 */

export interface ActivityAutoExpandState {
  /** Unfinished work: pending/processing ingest tasks + file-sync backlog; 0 = fully drained. */
  workCount: number
  /** Activity items currently running. */
  runningCount: number
  /** Previous running count (for the 0 → n "a task started" transition). */
  prevRunning: number
  /** Highest work count already announced to the user. */
  seenWork: number
  /** Watermark captured at manual collapse; null = not latched. */
  collapseLatch: number | null
  /** Current expanded state. */
  expanded: boolean
}

export interface ActivityAutoExpandDecision {
  /** Whether to call setExpanded(true). Never force-collapses. */
  expand: boolean
  /** Next value for the seenWork ref. */
  seenWork: number
  /** Next value for the collapse-latch ref. */
  collapseLatch: number | null
  /** Next value for the prevRunning ref. */
  prevRunning: number
}

export function decideActivityAutoExpand(
  state: ActivityAutoExpandState,
): ActivityAutoExpandDecision {
  const { workCount, runningCount, prevRunning, seenWork, collapseLatch, expanded } = state

  // Everything drained: reset bookkeeping so the NEXT batch auto-expands
  // even if it is smaller than the last one.
  if (workCount === 0) {
    return { expand: false, seenWork: 0, collapseLatch: null, prevRunning: runningCount }
  }

  const newWork = workCount > seenWork

  // Latched by a manual collapse: ignore already-seen work entirely.
  if (collapseLatch !== null && !newWork) {
    return { expand: false, seenWork, collapseLatch, prevRunning: runningCount }
  }
  // If latched and newWork arrived, the latch releases (return below clears it)
  // and the panel pops open for the new work.

  const expand =
    (newWork && !expanded) ||
    (runningCount > 0 && prevRunning === 0 && !expanded)

  return {
    expand,
    seenWork: Math.max(seenWork, workCount),
    collapseLatch: null,
    prevRunning: runningCount,
  }
}
