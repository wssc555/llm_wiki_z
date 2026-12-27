/**
 * Write-path coordination between the browser's review auto-save and a running
 * review-rebuild task (design doc §6.5 defenses 2+3, scoped to the task's
 * whole lifetime instead of the review page's mount).
 *
 * `auto-save.ts` rewrites review.json from the store list 1s after any review
 * mutation, while the worker's write-back rewrites it from its own outcome
 * list. Both writing at once lets the stale browser list resurrect entries the
 * rebuild deleted or revert its updates — even after the review page unmounts,
 * because the rebuild keeps running in the worker. The gate therefore:
 *
 * 1. on a pending/processing review-rebuild task for the viewed project:
 *    persists the store once (a mutation armed <1s earlier would otherwise be
 *    dropped by suspendAutoSave's timer clear, and the worker's write-back
 *    reads this file) and suspends review auto-save for the task's lifetime —
 *    independent of whether the review page is mounted;
 * 2. on the task reaching a terminal state: reloads review.json into the
 *    store, THEN resumes auto-save, so no later mutation can write a
 *    pre-rebuild list over the worker's results;
 * 3. when the user navigates to another project mid-rebuild: just resumes —
 *    the old project's review.json stays owned by the worker and the next
 *    visit loads it fresh from disk.
 *
 * Mutations other surfaces make while a rebuild runs are not persisted and are
 * discarded by the terminal disk reload (design doc §6.5: disk is
 * authoritative after the rebuild).
 */
import { useReviewStore, type ReviewItem } from "@/stores/review-store"
import { useWikiStore } from "@/stores/wiki-store"
import { resumeReviewAutoSave, suspendAutoSave } from "./auto-save"
import { subscribeIngestQueue, type IngestTask } from "./ingest-queue"
import { loadReviewItems, saveReviewItems } from "./persist"
import { isReviewRebuildTaskResult } from "./task-payloads"

/** How long a cancelled task may still be writing its partial outcome back;
 * past this the worker is presumed dead and the terminal reload proceeds. */
const CANCEL_GRACE_MS = 30_000
/** One delayed retry before the terminal reload gives up and resumes anyway. */
const RELOAD_RETRY_MS = 1_500

function activeRebuildFor(tasks: readonly IngestTask[], projectId: string): IngestTask | undefined {
  return tasks.find((task) =>
    task.projectId === projectId
    && task.kind === "review-rebuild"
    && (task.status === "pending" || task.status === "processing"))
}

/** A cancelled task that has not yet published its counts-bearing result. */
function awaitingCancelResult(tasks: readonly IngestTask[], projectId: string): boolean {
  return tasks.some((task) =>
    task.projectId === projectId
    && task.kind === "review-rebuild"
    && task.status === "cancelled"
    && !isReviewRebuildTaskResult(task.result))
}

export interface ReviewRebuildGate {
  /** Detach the queue and project listeners (tests; the app never tears down). */
  dispose(): void
}

export function createReviewRebuildGate(): ReviewRebuildGate {
  let suspendedProjectId: string | null = null
  let lastTasks: readonly IngestTask[] = []
  let graceTimer: ReturnType<typeof setTimeout> | null = null
  let terminalizing = false
  let disposed = false

  function clearGrace(): void {
    if (graceTimer) {
      clearTimeout(graceTimer)
      graceTimer = null
    }
  }

  async function reloadThenResume(projectId: string): Promise<void> {
    const project = useWikiStore.getState().project
    if (project?.id === projectId) {
      let loaded: ReviewItem[] | null = null
      for (let attempt = 0; attempt < 2 && loaded === null; attempt += 1) {
        if (attempt > 0) await new Promise<void>((resolve) => setTimeout(resolve, RELOAD_RETRY_MS))
        try {
          loaded = await loadReviewItems(project.path)
        } catch (err) {
          console.error("[ReviewRebuildGate] terminal review reload failed:", err)
        }
      }
      // The user may have switched projects while the reload ran; never write
      // the old project's list into the new project's store.
      if (loaded && useWikiStore.getState().project?.id === projectId) {
        useReviewStore.getState().setItems(loaded)
      }
    }
    // A retry may have re-armed the task while the reload was in flight: keep
    // the write path blocked and stay in the suspended state.
    if (activeRebuildFor(lastTasks, projectId)) return
    suspendedProjectId = null
    resumeReviewAutoSave()
  }

  /** Run the terminal sequence once; a racing snapshot must not stack reloads. */
  function beginTerminal(projectId: string): void {
    if (terminalizing) return
    terminalizing = true
    void reloadThenResume(projectId).finally(() => { terminalizing = false })
  }

  function handleTasks(tasks: readonly IngestTask[]): void {
    if (disposed) return
    lastTasks = tasks
    const project = useWikiStore.getState().project
    if (!project) return
    if (activeRebuildFor(tasks, project.id)) {
      clearGrace()
      if (suspendedProjectId === project.id) return
      suspendedProjectId = project.id
      suspendAutoSave()
      // Persist what the store holds right now: suspendAutoSave dropped any
      // armed debounced save, and this write happens long before the
      // executor's write-back (the rebuild runs LLM analysis first).
      void saveReviewItems(project.path, useReviewStore.getState().items)
        .catch((err) => console.error("[ReviewRebuildGate] pre-rebuild flush failed:", err))
      return
    }
    if (suspendedProjectId !== project.id) return
    if (graceTimer) {
      if (!awaitingCancelResult(tasks, project.id)) {
        // The awaited final result landed: run the terminal reload now.
        clearGrace()
      } else {
        return
      }
    }
    if (awaitingCancelResult(tasks, project.id)) {
      // The executor publishes "cancelled" before its final onResult; wait for
      // the counts-bearing result so the reload follows the write-back.
      const waitingFor = project.id
      graceTimer = setTimeout(() => {
        graceTimer = null
        if (activeRebuildFor(lastTasks, waitingFor)) return
        beginTerminal(waitingFor)
      }, CANCEL_GRACE_MS)
      return
    }
    beginTerminal(project.id)
  }

  const unsubscribeQueue = subscribeIngestQueue(handleTasks)
  const unsubscribeProject = useWikiStore.subscribe((state) => {
    const projectId = state.project?.id ?? null
    if (suspendedProjectId && projectId !== suspendedProjectId) {
      // Navigating away: the old project's review.json stays owned by the
      // worker; the new project's store must save freely again. No reload —
      // the next visit to the old project loads its review.json fresh.
      clearGrace()
      suspendedProjectId = null
      resumeReviewAutoSave()
    }
  })

  return {
    dispose(): void {
      disposed = true
      clearGrace()
      unsubscribeQueue()
      unsubscribeProject()
    },
  }
}

/** Install the app-lifetime gate next to setupAutoSave(). */
export function setupReviewRebuildGate(): void {
  createReviewRebuildGate()
}
