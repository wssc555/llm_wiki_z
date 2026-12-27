import { autoIngest } from "@/lib/ingest"
import type { WikiState } from "@/stores/wiki-store"
import type { QueueTask, TaskExecution } from "@/lib/task-queue-core"
import { pipelineContext } from "./context"
import type { WorkerEvent } from "./protocol"
import { finishWorkerTrace } from "./trace"
import { acquireProjectLease } from "./lease"
import { cleanupSource } from "./source-cleanup"
import { withProjectLock } from "@/lib/project-mutex"
import { loadReviewItems, saveReviewItems } from "@/lib/persist"
import { currentPipeline } from "./context"
import { reviewIdFor, normalizeReviewItems } from "./reviews"
import type { ReviewItem } from "@/stores/review-store"
import { sweepResolvedReviews } from "@/lib/sweep-reviews"
import { normalizeParsingConcurrency, preprocessSourceFiles } from "@/lib/source-preprocess"

/** Per-request wait bound; the server may still finish its extraction thread. */
const WORKER_PREPROCESS_TIMEOUT_MS = 90_000

/** Ingest executions carry the ingest-only callbacks/commit turn from core. */
export interface IngestTaskExecution extends TaskExecution {
  onFileWritten: (path: string) => void
  onCleanupComplete: () => Promise<void>
  runCommit: <T>(operation: () => Promise<T>) => Promise<T>
}

function ingestSource(task: QueueTask): { sourcePath: string; folderContext: string } {
  if (
    task.kind !== "ingest"
    || typeof task.payload !== "object"
    || task.payload === null
    || Array.isArray(task.payload)
    || !("sourcePath" in task.payload)
    || typeof task.payload.sourcePath !== "string"
  ) {
    throw new Error("Ingest task payload is missing sourcePath")
  }
  const folderContext = "folderContext" in task.payload && typeof task.payload.folderContext === "string"
    ? task.payload.folderContext
    : ""
  return { sourcePath: task.payload.sourcePath, folderContext }
}

async function runQueueMaintenance(
  state: WikiState,
  signal: AbortSignal,
  emit: (event: WorkerEvent) => void,
  operation: (signal: AbortSignal) => Promise<void>,
): Promise<void> {
  if (signal.aborted) throw new Error("Ingest cancelled")
  const lease = await acquireProjectLease(state.project!.id)
  const controller = new AbortController()
  const abort = () => controller.abort()
  signal.addEventListener("abort", abort, { once: true })
  lease.signal.addEventListener("abort", abort, { once: true })
  if (signal.aborted || lease.signal.aborted) controller.abort()
  try {
    await pipelineContext.run({
      state, leaseToken: lease.token, signal: controller.signal, emit, activities: [], reviews: [],
    }, () => withProjectLock(state.project!.path, async () => {
      if (controller.signal.aborted) throw new Error("Ingest cancelled")
      await operation(controller.signal)
      lease.check()
    }))
  } finally {
    signal.removeEventListener("abort", abort)
    lease.signal.removeEventListener("abort", abort)
    await lease.release()
  }
}

export async function cleanupIngestSource(
  task: QueueTask,
  state: WikiState,
  signal: AbortSignal,
  emit: (event: WorkerEvent) => void,
): Promise<void> {
  const { sourcePath } = ingestSource(task)
  await runQueueMaintenance(state, signal, emit, async () => {
    await cleanupSource(state.project!.path, `${state.project!.path}/${sourcePath}`, true)
  })
}

export async function sweepIngestReviews(
  state: WikiState,
  signal: AbortSignal,
  emit: (event: WorkerEvent) => void,
): Promise<void> {
  await runQueueMaintenance(state, signal, emit, async (maintenanceSignal) => {
    const context = currentPipeline()
    const items = normalizeReviewItems(await loadReviewItems(state.project!.path, { strict: true }))
    context.reviewItems = items
    await sweepResolvedReviews(state.project!.path, maintenanceSignal)
    if (maintenanceSignal.aborted) return
    await saveReviewItems(state.project!.path, items)
  })
}

/** Lease the whole pipeline, including parsing/image writes and embedding commits. */
export async function executeIngest(
  execution: IngestTaskExecution,
  state: WikiState,
  emit: (event: WorkerEvent) => void,
): Promise<string[]> {
  const project = state.project!
  const source = ingestSource(execution.task)
  const lease = await acquireProjectLease(project.id)
  const controller = new AbortController()
  const abort = () => controller.abort()
  execution.signal.addEventListener("abort", abort, { once: true })
  lease.signal.addEventListener("abort", abort, { once: true })
  if (execution.signal.aborted) controller.abort()
  if (lease.signal.aborted) controller.abort()
  try {
    return await pipelineContext.run({
      state, leaseToken: lease.token, signal: controller.signal, emit, activities: [], reviews: [],
    }, async () => {
      let error: string | undefined
      try {
        if (execution.task.needsCleanup) {
          await withProjectLock(project.path, async () => {
            if (controller.signal.aborted) throw new Error("Ingest cancelled")
            await cleanupSource(project.path, `${project.path}/${source.sourcePath}`, true)
            await execution.onCleanupComplete()
          })
        }
        // Extraction belongs to the task now: it runs under this task's
        // project lease and abort signal instead of blocking the browser's
        // enqueue path. A timeout is a visible task failure; cancellation is
        // propagated through the shared controller.
        const parsingConcurrency = normalizeParsingConcurrency(
          state.generalConfig?.parsingConcurrency ?? 1,
        )
        let preprocessError: unknown
        await preprocessSourceFiles(
          [`${project.path}/${source.sourcePath}`],
          parsingConcurrency,
          {
            timeoutMs: WORKER_PREPROCESS_TIMEOUT_MS,
            signal: controller.signal,
            onFailure: (_path, error) => { preprocessError = error },
          },
        )
        if (controller.signal.aborted) throw new Error("Ingest cancelled")
        lease.check()
        if (preprocessError) {
          const message = preprocessError instanceof Error ? preprocessError.message : String(preprocessError)
          throw new Error(`Source preprocessing failed: ${message}`)
        }
        const files = await autoIngest(
          project.path, `${project.path}/${source.sourcePath}`, state.llmConfig,
          controller.signal, source.folderContext, execution.onFileWritten,
          {
            runCommit: execution.runCommit,
            traceTaskId: execution.task.id,
            persistReviews: async () => {
              lease.check()
              const pendingReviews = currentPipeline().reviews as Omit<ReviewItem, "id" | "resolved" | "createdAt">[]
              if (!pendingReviews.length) return
              const saved = await loadReviewItems(project.path, { strict: true })
              const incoming = pendingReviews.map((item) => ({
                ...item, id: reviewIdFor(item), resolved: false, createdAt: Date.now(),
              }))
              await saveReviewItems(project.path, normalizeReviewItems([...saved, ...incoming]))
            },
          },
        )
        lease.check()
        return files
      } catch (failure) {
        // A lease-loss abort surfaces as an opaque AbortError from in-flight
        // requests; the stored lease failure is the actual root cause and may
        // be transient (another writer held the lease).
        const rootCause = lease.failure ?? failure
        error = rootCause instanceof Error ? rootCause.message : String(rootCause)
        throw rootCause
      } finally { finishWorkerTrace(execution.task.id, error) }
    })
  } finally {
    execution.signal.removeEventListener("abort", abort)
    lease.signal.removeEventListener("abort", abort)
    await lease.release().catch((error) => {
      console.error("[ingest-worker] lease release failed", error)
    })
  }
}
