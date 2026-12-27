import type { WikiState } from "@/stores/wiki-store"
import type { TaskExecution } from "@/lib/task-queue-core"
import { parseDedupMergePayload, type DedupMergeResult } from "@/lib/task-payloads"
import { executeMerge } from "@/lib/dedup-merge-runner"
import { acquireProjectLease } from "./lease"
import { pipelineContext } from "./context"
import type { WorkerEvent } from "./protocol"

/** Thin worker adapter: decode payload → merge under lease → publish summary. */
export async function executeDedupMergeTask(
  execution: TaskExecution,
  state: WikiState,
  emit: (event: WorkerEvent) => void,
): Promise<DedupMergeResult> {
  const payload = parseDedupMergePayload(execution.task.payload)
  const project = state.project
  if (!project) throw new Error("Dedup merge requires a project")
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
      const result = await executeMerge(
        project.path,
        payload.group,
        payload.canonicalSlug,
        state.llmConfig,
        { signal: controller.signal },
      )
      lease.check()
      const summary: DedupMergeResult = {
        mergedInto: payload.canonicalSlug,
        pages: [...new Set([
          result.canonicalPath,
          ...result.rewrites.map((rewrite) => rewrite.path),
          ...result.pagesToDelete,
        ])],
      }
      await execution.onResult(summary)
      return summary
    })
  } finally {
    execution.signal.removeEventListener("abort", abort)
    lease.signal.removeEventListener("abort", abort)
    await lease.release().catch((error) => {
      console.error("[ingest-worker] lease release failed", error)
    })
  }
}
