/**
 * Browser facade for dedup-merge queue tasks. Execution and persistence live
 * in the background worker's generalized task queue; this module keeps the
 * maintenance UI's historical API by projecting the shared queue snapshot.
 */
import { useWikiStore } from "@/stores/wiki-store"
import { groupKey } from "./dedup-keys"
import type { DuplicateGroup } from "@/lib/dedup"
import { parseDedupMergePayload } from "./task-payloads"
import type { IngestCommand, QueueTaskInput } from "./ingest-worker/protocol"
import type { QueueTask } from "./task-queue-core"
import { randomUUID } from "./uuid"
import { sendIngestCommand } from "./ingest-queue-commands"
import {
  attachQueueView, clearQueueView, getQueueSnapshot, getViewedProjectId,
  getIngestWorkerStatus, refreshQueueView, subscribeQueueSnapshot, waitForIngestCommand,
} from "./ingest-queue-view"

export { groupKey } from "./dedup-keys"

// ── Types ─────────────────────────────────────────────────────────────────

export interface DedupTask {
  id: string
  projectId: string
  group: DuplicateGroup
  canonicalSlug: string
  status: "pending" | "processing" | "done" | "failed"
  addedAt: number
  error: string | null
  retryCount: number
}

// ── State ─────────────────────────────────────────────────────────────────

let currentProjectId = ""
let unsubscribe: (() => void) | undefined
let lastStatuses = new Map<string, QueueTask["status"]>()

function rawDedupTasks(projectId = currentProjectId): QueueTask[] {
  if (!projectId) return []
  return getQueueSnapshot().tasks.filter((task) =>
    task.kind === "dedup-merge" && (!task.projectId || task.projectId === projectId),
  )
}

function tryDedupPayload(payload: unknown) {
  try {
    return parseDedupMergePayload(payload)
  } catch {
    return null
  }
}

function projectDedupTask(task: QueueTask): DedupTask | null {
  if (task.kind !== "dedup-merge") return null
  if (task.status === "done" || task.status === "cancelled") return null
  const payload = tryDedupPayload(task.payload)
  if (!payload) return null
  return {
    id: task.id,
    projectId: task.projectId,
    group: payload.group,
    canonicalSlug: payload.canonicalSlug,
    status: task.status,
    addedAt: task.addedAt,
    error: task.error,
    retryCount: task.retryCount,
  }
}

function detachSubscription(): void {
  unsubscribe?.()
  unsubscribe = undefined
  lastStatuses = new Map()
}

function ensureSubscribed(): void {
  if (unsubscribe) return
  unsubscribe = subscribeQueueSnapshot((tasks) => {
    if (!currentProjectId) return
    const mine = tasks.filter((task) =>
      task.kind === "dedup-merge" && (!task.projectId || task.projectId === currentProjectId),
    )
    const next = new Map<string, QueueTask["status"]>()
    for (const task of mine) {
      next.set(task.id, task.status)
      const previous = lastStatuses.get(task.id)
      if (
        previous
        && (previous === "pending" || previous === "processing")
        && task.status === "done"
      ) {
        useWikiStore.getState().bumpDataVersion()
      }
    }
    lastStatuses = next
  })
}

function workerKnownOffline(projectId: string): boolean {
  return getViewedProjectId() === projectId
    && getIngestWorkerStatus().workerOnline === false
}

async function sendDedupCommand(command: IngestCommand, waitForReceipt: boolean): Promise<void> {
  if (!currentProjectId) return
  const projectId = currentProjectId
  const receipt = await sendIngestCommand(projectId, command)
  if (waitForReceipt && !workerKnownOffline(projectId)) {
    await waitForIngestCommand(projectId, receipt.commandId)
  }
  if (getViewedProjectId() === projectId) {
    await refreshQueueView().catch((error) => console.warn("[Dedup Queue] refresh failed", error))
  }
}

// ── Queue Operations ──────────────────────────────────────────────────────

/**
 * Add a merge to the queue. The project MUST be the currently-active
 * project. Idempotent on the same group via the engine's conflict key;
 * re-enqueueing a restored backlog group clears its held flag.
 */
export async function enqueueMerge(
  projectId: string,
  group: DuplicateGroup,
  canonicalSlug: string,
): Promise<string> {
  if (!currentProjectId || currentProjectId !== projectId) {
    throw new Error(
      `enqueueMerge: project ${projectId} is not the active project (current: ${currentProjectId || "<none>"})`,
    )
  }
  const key = groupKey(group.slugs)
  const existing = rawDedupTasks(projectId).find((task) => {
    if (task.status === "done") return false
    const payload = tryDedupPayload(task.payload)
    return payload !== null && groupKey(payload.group.slugs) === key
  })
  const id = existing?.id ?? `dedup-${randomUUID()}`
  const input: QueueTaskInput = { id, kind: "dedup-merge", payload: { group, canonicalSlug } }
  await sendDedupCommand({ type: "enqueue", tasks: [input] }, true)
  return id
}

/** Reset a failed/cancelled (or held restored) task so it gets another shot. */
export async function retryTask(taskId: string): Promise<void> {
  if (!currentProjectId) return
  if (!rawDedupTasks().some((task) => task.id === taskId)) return
  await sendDedupCommand({ type: "retry", taskIds: [taskId] }, false)
}

/** Release every restored pending backup task for the current project. */
export function resumeProcessing(): void {
  if (!currentProjectId) return
  void sendDedupCommand({ type: "clearHeld" }, false).catch((error) =>
    console.error("[Dedup Queue] resume failed:", error),
  )
}

/** Cancel/delete a task; an in-flight merge is aborted by the engine barrier. */
export async function cancelTask(taskId: string): Promise<void> {
  if (!currentProjectId) return
  if (!rawDedupTasks().some((task) => task.id === taskId)) return
  await sendDedupCommand({ type: "cancel", taskIds: [taskId] }, true)
}

export function getQueue(): readonly DedupTask[] {
  const out: DedupTask[] = []
  for (const task of rawDedupTasks()) {
    const projected = projectDedupTask(task)
    if (projected) out.push(projected)
  }
  return out
}

export function getQueueSummary(): {
  pending: number
  processing: number
  failed: number
  total: number
  restoredBacklogWaiting: boolean
} {
  const queue = getQueue()
  return {
    pending: queue.filter((task) => task.status === "pending").length,
    processing: queue.filter((task) => task.status === "processing").length,
    failed: queue.filter((task) => task.status === "failed").length,
    total: queue.length,
    restoredBacklogWaiting: rawDedupTasks().some((task) =>
      task.status === "pending" && task.held === true,
    ),
  }
}

/** Test-only: wipe in-memory state without touching disk or the shared view. */
export function clearQueueState(): void {
  detachSubscription()
  currentProjectId = ""
}

/** Project-switch handshake: detach the shared queue view for this project. */
export async function pauseQueue(): Promise<void> {
  const previous = currentProjectId
  detachSubscription()
  currentProjectId = ""
  if (previous && getViewedProjectId() === previous) clearQueueView()
}

/**
 * Attach the shared queue view to this project. Restored pending dedup tasks
 * are held by the engine and wait for resumeProcessing() or a fresh enqueue.
 */
export async function restoreQueue(projectId: string, _projectPath: string): Promise<void> {
  detachSubscription()
  currentProjectId = projectId
  const alreadyAttached = getViewedProjectId() === projectId
  if (!alreadyAttached) await attachQueueView(projectId)
  ensureSubscribed()
  if (alreadyAttached) {
    await refreshQueueView().catch((error) => console.warn("[Dedup Queue] refresh failed:", error))
  }
}
