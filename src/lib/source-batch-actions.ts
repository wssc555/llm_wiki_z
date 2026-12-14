import {
  batchIngestSkippedCount,
  type BatchIngestPlan,
} from "@/lib/source-batch-ingest"

/**
 * Orchestration of the two destructive batch actions (design doc §5.2/§5.3).
 *
 * The view owns UI state and i18n; everything here is side effects behind
 * injected deps so the call ORDER — confirm → cancel queued → clean derived
 * data → enqueue/persist — is testable without a component harness.
 */

export interface BatchIngestFlowOutcome {
  /** False when the overwrite confirmation was declined: nothing ran at all. */
  confirmed: boolean
  queued: number
  overwritten: number
  /** Plan skips + anything the enqueue layer dropped (e.g. no usable LLM). */
  skipped: number
}

export interface BatchIngestFlowDeps {
  /**
   * Destructive overwrite confirmation. Invoked ONLY when R (toOverwrite) is
   * non-empty; a false return aborts the whole batch — P is not queued either
   * (design §5.2: "用户取消 → 整个批量提取终止").
   */
  confirmOverwrite: (overwriteCount: number, totalCount: number) => Promise<boolean>
  /** Cancel still-queued tasks for every target path (P ∪ R). */
  cancelQueued: (paths: string[]) => Promise<unknown>
  /** Wipe derived data; invoked only with R. */
  deleteDerived: (paths: string[]) => Promise<unknown>
  /** Queue P ∪ R; returns the task ids actually enqueued. */
  enqueue: (paths: string[]) => Promise<string[]>
}

export async function runBatchIngestFlow(
  plan: BatchIngestPlan,
  targets: readonly string[],
  deps: BatchIngestFlowDeps,
): Promise<BatchIngestFlowOutcome> {
  const skipped = batchIngestSkippedCount(plan)
  if (targets.length === 0) {
    return { confirmed: false, queued: 0, overwritten: 0, skipped }
  }

  if (plan.toOverwrite.length > 0) {
    const confirmed = await deps.confirmOverwrite(plan.toOverwrite.length, targets.length)
    if (!confirmed) {
      return { confirmed: false, queued: 0, overwritten: 0, skipped }
    }
  }

  // 1) Anything still queued for the selected paths must go first, or the
  //    old task races the fresh re-ingest.
  await deps.cancelQueued([...targets])
  // 2) Wipe derived data — overwrite part only; fresh files have no cache.
  if (plan.toOverwrite.length > 0) {
    await deps.deleteDerived([...plan.toOverwrite])
  }
  // 3) Queue P ∪ R.
  const ids = await deps.enqueue([...targets])

  return {
    confirmed: true,
    queued: ids.length,
    overwritten: plan.toOverwrite.length,
    skipped: skipped + (targets.length - ids.length),
  }
}

export interface ReingestTaskFlowDeps {
  /** Wipe the wiki pages + vector chunks derived from the given sources. */
  deleteDerived: (sourcePaths: string[]) => Promise<unknown>
  /** Forget the finished row and queue a fresh pending task at the tail. */
  requeue: (sourcePaths: string[]) => Promise<unknown>
}

/**
 * Re-extract a single already-ingested source (design doc 需求 3, `done` path).
 *
 * Shares the batch-overwrite order — derived data first, requeue second — so a
 * fresh run can never read the pages it is about to replace. The confirmation
 * dialog is a UI concern and stays with the caller (the dock), which is why
 * this takes no `confirm` dependency.
 */
export async function runReingestTaskFlow(
  sourcePaths: readonly string[],
  deps: ReingestTaskFlowDeps,
): Promise<void> {
  if (sourcePaths.length === 0) return
  await deps.deleteDerived([...sourcePaths])
  await deps.requeue([...sourcePaths])
}

export interface RemoveSourcesFlowResult {
  /** False when the confirmation was declined or there was nothing to remove. */
  confirmed: boolean
  removed: string[]
}

export interface RemoveSourcesFlowDeps {
  /** Destructive confirmation; must run before any cleanup happens. */
  confirmRemove: () => Promise<boolean>
  /** Cancel still-queued tasks for the paths being removed. */
  cancelQueued: (paths: string[]) => Promise<unknown>
  /** Clean derived wiki data (pages, embeddings, caches) without touching files. */
  deleteDerived: (paths: string[]) => Promise<unknown>
  /** Record the removal (removed-sources.json). */
  persistRemoval: (paths: string[]) => Promise<unknown>
}

export async function runRemoveSourcesFlow(
  paths: readonly string[],
  deps: RemoveSourcesFlowDeps,
): Promise<RemoveSourcesFlowResult> {
  if (paths.length === 0) {
    return { confirmed: false, removed: [] }
  }
  const confirmed = await deps.confirmRemove()
  if (!confirmed) {
    return { confirmed: false, removed: [] }
  }

  await deps.cancelQueued([...paths])
  await deps.deleteDerived([...paths])
  await deps.persistRemoval([...paths])
  return { confirmed: true, removed: [...paths] }
}
