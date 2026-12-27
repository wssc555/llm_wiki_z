import type { WikiState } from "@/stores/wiki-store"
import type { TaskExecution } from "@/lib/task-queue-core"
import {
  parseReviewRebuildPayload,
  reviewItemFromSnapshot,
  type ReviewRebuildTaskResult,
} from "@/lib/task-payloads"
import { applyReviewRebuild, runReviewRebuild } from "@/lib/review-rebuild"
import { clampReviewRebuildConcurrency } from "@/lib/concurrency-limits"
import { DEFAULT_REVIEW_REBUILD_CONCURRENCY } from "@/lib/concurrency-defaults"
import { withProjectLock } from "@/lib/project-mutex"
import { loadReviewItems, saveReviewItems } from "@/lib/persist"
import { acquireProjectLease } from "./lease"
import { pipelineContext } from "./context"
import type { WorkerEvent } from "./protocol"

/**
 * Run a batch review rebuild on the worker: analyze the snapshotted items,
 * write the outcome back against the current on-disk review list, and stream
 * progress/final counts through `execution.onResult`.
 */
export async function executeReviewRebuildTask(
  execution: TaskExecution,
  state: WikiState,
  emit: (event: WorkerEvent) => void,
): Promise<ReviewRebuildTaskResult> {
  const payload = parseReviewRebuildPayload(execution.task.payload)
  const project = state.project
  if (!project) throw new Error("Review rebuild requires a project")
  const items = payload.items.map(reviewItemFromSnapshot)
  const pendingTotal = items.filter((item) => !item.resolved).length

  const lease = await acquireProjectLease(project.id)
  const controller = new AbortController()
  const abort = () => controller.abort()
  execution.signal.addEventListener("abort", abort, { once: true })
  lease.signal.addEventListener("abort", abort, { once: true })
  if (execution.signal.aborted || lease.signal.aborted) controller.abort()
  try {
    return await pipelineContext.run({
      state, leaseToken: lease.token, signal: controller.signal, emit, activities: [], reviews: [],
    }, async () => {
      await execution.onResult({ phase: "rules", done: 0, total: pendingTotal })
      const concurrency = clampReviewRebuildConcurrency(
        state.generalConfig?.reviewRebuildConcurrency ?? DEFAULT_REVIEW_REBUILD_CONCURRENCY,
      )
      const outcome = await runReviewRebuild({
        projectPath: project.path,
        llmConfig: state.llmConfig,
        items,
        signal: controller.signal,
        concurrency,
        onProgress: (done, total) => {
          // Progress persists best-effort; the final onResult below is awaited.
          void execution.onResult({ phase: "llm", done, total }).catch(() => {})
        },
      })
      // Partial results from a cancelled run still land; a lost lease does not.
      lease.check()
      await withProjectLock(project.path, async () => {
        lease.check()
        const current = await loadReviewItems(project.path, { strict: true })
        const next = applyReviewRebuild(current, outcome)
        const changed = next.length !== current.length
          || next.some((item, index) => item !== current[index])
        if (changed) await saveReviewItems(project.path, next)
      })
      const result: ReviewRebuildTaskResult = {
        phase: "done",
        done: Math.max(0, pendingTotal - outcome.counts.unprocessed),
        total: pendingTotal,
        counts: outcome.counts,
        failures: outcome.failures,
        llmSkipped: outcome.llmSkipped,
        cancelled: outcome.cancelled,
      }
      await execution.onResult(result)
      return result
    })
  } finally {
    execution.signal.removeEventListener("abort", abort)
    lease.signal.removeEventListener("abort", abort)
    await lease.release().catch((error) => {
      console.error("[ingest-worker] lease release failed", error)
    })
  }
}
