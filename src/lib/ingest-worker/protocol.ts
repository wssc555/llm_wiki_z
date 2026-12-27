/**
 * Shared wire protocol between the browser, Python control plane, and the
 * headless Node ingest worker (see docs/plans/2026-12-22-background-ingest-worker-design.md §4.3–4.4).
 */

export type TaskKind = "ingest" | "review-rebuild" | "dedup-merge"

export interface QueueTaskInput {
  id?: string
  kind: TaskKind
  payload: unknown
}

export type IngestCommand =
  | { type: "enqueue"; tasks: QueueTaskInput[] }
  | { type: "cancel"; taskIds: string[] }
  | { type: "cancelAll" }
  | { type: "retry"; taskIds: string[] }
  | { type: "retryAllFailed" }
  | { type: "reingest"; taskId: string }
  | { type: "move"; taskId: string; toIndex: number }
  | { type: "remove"; taskIds: string[] }
  | { type: "clearCompleted" }
  | { type: "clearHeld" }
  | { type: "pause" }
  | { type: "resume" }
  | { type: "setLimit"; n: number }
  | { type: "reloadConfig"; configRevision: number }

/** A command persisted in the per-project JSONL inbox. */
export interface InboxCommandRecord {
  /** Stable server-assigned ID used by the worker for deduplication. */
  commandId: string
  /** Client-supplied key for safe retries; server assigns commandId once. */
  idempotencyKey: string
  command: IngestCommand
  ts: number
}

export interface WorkerEvent {
  name:
    | "ingest://queue-updated"
    | "ingest://trace"
    | "ingest://status"
    | "scheduled-import://status"
  payload: Record<string, unknown>
  /** Monotonically increasing per-project queue revision. */
  revision?: number
  ts?: number
}

export interface WorkerHeartbeat {
  projectId?: string
  workerOnline: boolean
  instanceId: string
  generation: number
  serverInstanceId: string
  revision?: number
  paused?: boolean
  blockedOnLlmConfig?: boolean
  workerUnavailable?: boolean
  inboxCorrupt?: boolean
  lastEventTs?: number
}

export const INGEST_EVENT_QUEUE_UPDATED = "ingest://queue-updated"
export const INGEST_EVENT_TRACE = "ingest://trace"
export const INGEST_EVENT_STATUS = "ingest://status"
export const SCHEDULED_IMPORT_EVENT_STATUS = "scheduled-import://status"

export function makeIdempotencyKey(prefix: string): string {
  const rand = Math.random().toString(36).slice(2, 10)
  return `${prefix}-${Date.now().toString(36)}-${rand}`
}
