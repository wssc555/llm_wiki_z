import type { WikiState } from "@/stores/wiki-store"
import type { TaskExecution, TaskKind } from "@/lib/task-queue-core"
import type { WorkerEvent } from "./protocol"
import { executeIngest, type IngestTaskExecution } from "./pipeline"
import { executeReviewRebuildTask } from "./review-rebuild-task"
import { executeDedupMergeTask } from "./dedup-merge-task"

export type WorkerTaskExecutor = (
  execution: TaskExecution,
  state: WikiState,
  emit: (event: WorkerEvent) => void,
) => Promise<unknown>

/** Collect streamed + returned written files for an ingest task. */
export function createIngestExecutor(execute: typeof executeIngest): WorkerTaskExecutor {
  return async (execution, state, emit) => {
    const written = new Set<string>()
    const ingestExecution: IngestTaskExecution = {
      task: execution.task,
      signal: execution.signal,
      onResult: execution.onResult,
      onFileWritten: (path) => { written.add(path) },
      onCleanupComplete: execution.onCleanupComplete ?? (async () => {}),
      runCommit: execution.runCommit ?? ((operation) => operation()),
    }
    const files = await execute(ingestExecution, state, emit)
    if (!files.length) throw new Error("Ingest produced no output files")
    return [...new Set([...files, ...written])]
  }
}

export function createWorkerExecutors(
  ingest: typeof executeIngest = executeIngest,
): Record<TaskKind, WorkerTaskExecutor> {
  return {
    ingest: createIngestExecutor(ingest),
    "review-rebuild": executeReviewRebuildTask,
    "dedup-merge": executeDedupMergeTask,
  }
}
