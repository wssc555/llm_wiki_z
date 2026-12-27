/** Browser compatibility facade. Execution and queue persistence belong to Node. */
import { fetchIngestResource, sendIngestCommand } from "./ingest-queue-commands"
import { randomUUID } from "./uuid"
import { isLlmBlockedError } from "./ingest-llm-banner"
import type { IngestCommand, QueueTaskInput, TaskKind } from "./ingest-worker/protocol"
import type { QueueTask } from "./task-queue-core"
import type { ReviewRebuildPayload, ReviewRebuildSnapshotItem } from "./task-payloads"
import {
  attachQueueView, clearQueueView, getQueueSnapshot as getRawQueueSnapshot, getViewedProjectId,
  getIngestWorkerStatus, IngestCommandPendingError, readQueueSnapshot, refreshQueueView,
  subscribeQueueSnapshot as subscribeRawQueueSnapshot, waitForIngestCommand,
  type QueueSnapshot,
} from "./ingest-queue-view"

export interface IngestTask {
  id: string
  projectId: string
  kind: TaskKind
  /** Raw per-kind payload (ingest: sourcePath/folderContext; rebuild: items; dedup: group/canonicalSlug). */
  payload: unknown
  /** Per-kind result data (ingest: written file paths; rebuild: progress/counts/failures). */
  result?: unknown
  held?: boolean
  sourcePath: string
  folderContext: string
  status: "pending" | "processing" | "done" | "failed" | "cancelled"
  addedAt: number
  error: string | null
  retryCount: number
  transientFails?: number
  writtenFiles?: string[]
  completedAt?: number
  retryAt?: number
  needsCleanup?: boolean
}

export { getIngestWorkerStatus, IngestCommandPendingError }
export const subscribeIngestQueue = subscribeQueueSnapshot
export function getQueue(): readonly IngestTask[] {
  return getRawQueueSnapshot().tasks.map(projectTask)
}
export function getCompletedTasks(): readonly IngestTask[] { return getQueue().filter((task) => task.status === "done") }

function rawTaskKind(task: QueueTask): TaskKind {
  return task.kind === "review-rebuild" || task.kind === "dedup-merge" ? task.kind : "ingest"
}

function rawIngestSource(task: QueueTask): string {
  if (rawTaskKind(task) !== "ingest") return ""
  if (
    typeof task.payload === "object"
    && task.payload !== null
    && !Array.isArray(task.payload)
    && "sourcePath" in task.payload
    && typeof task.payload.sourcePath === "string"
  ) {
    return task.payload.sourcePath
  }
  // Legacy v1 snapshots held sourcePath at the top level.
  return "sourcePath" in task && typeof task.sourcePath === "string" ? task.sourcePath : ""
}

function projectTask(task: QueueTask): IngestTask {
  const kind = rawTaskKind(task)
  let sourcePath = ""
  let folderContext = ""
  if (
    kind === "ingest"
    && typeof task.payload === "object"
    && task.payload !== null
    && !Array.isArray(task.payload)
    && "sourcePath" in task.payload
    && typeof task.payload.sourcePath === "string"
  ) {
    sourcePath = task.payload.sourcePath
    if ("folderContext" in task.payload && typeof task.payload.folderContext === "string") {
      folderContext = task.payload.folderContext
    }
  } else if (kind === "ingest") {
    if ("sourcePath" in task && typeof task.sourcePath === "string") sourcePath = task.sourcePath
    if ("folderContext" in task && typeof task.folderContext === "string") folderContext = task.folderContext
  }
  const writtenFiles = kind === "ingest"
    ? Array.isArray(task.result)
      ? task.result.filter((file): file is string => typeof file === "string")
      : "writtenFiles" in task && Array.isArray(task.writtenFiles)
        ? task.writtenFiles.filter((file): file is string => typeof file === "string")
        : undefined
    : undefined
  return {
    id: task.id,
    projectId: task.projectId,
    kind,
    payload: !("payload" in task) && "sourcePath" in task
      ? { sourcePath, folderContext }
      : task.payload,
    result: task.result,
    held: task.held,
    sourcePath,
    folderContext,
    status: task.status,
    addedAt: task.addedAt,
    error: task.error,
    retryCount: task.retryCount,
    transientFails: task.transientFails,
    writtenFiles,
    completedAt: task.completedAt,
    retryAt: task.retryAt,
    needsCleanup: task.needsCleanup,
  }
}

function subscribeQueueSnapshot(listener: (tasks: readonly IngestTask[]) => void): () => void {
  return subscribeRawQueueSnapshot((tasks) => listener(tasks.map(projectTask)))
}

function activeProject(): string {
  const id = getViewedProjectId()
  if (!id) throw new Error("No active ingest project")
  return id
}

async function command(value: IngestCommand): Promise<void> {
  const id = activeProject()
  await sendIngestCommand(id, value)
  if (id === getViewedProjectId()) await refreshQueueView()
}

function sendControl(value: IngestCommand): void {
  if (!getViewedProjectId()) return
  void command(value).catch((error) => console.error("[Ingest command]", error))
}

export function setIngestWorkerLimit(limit: number): void {
  sendControl({ type: "setLimit", n: Math.max(1, Math.min(8, Math.floor(limit) || 1)) })
}
export function getIngestWorkerLimit(): number { return getRawQueueSnapshot().workerLimit ?? 1 }
export function pauseProcessing(): void { sendControl({ type: "pause" }) }
export function resumeProcessing(): void { sendControl({ type: "resume" }) }
export function isQueuePaused(): boolean {
  const snapshot = getRawQueueSnapshot()
  return snapshot.userPaused ?? snapshot.paused ?? false
}
export async function reloadIngestConfig(configRevision: number): Promise<void> {
  if (getViewedProjectId()) await command({ type: "reloadConfig", configRevision })
}

export function getQueueSummary() {
  const tasks = getQueue()
  const value = getRawQueueSnapshot()
  const worker = getIngestWorkerStatus()
  return {
    pending: tasks.filter((task) => task.status === "pending").length,
    processing: tasks.filter((task) => task.status === "processing").length,
    failed: tasks.filter((task) => task.status === "failed").length,
    cancelled: tasks.filter((task) => task.status === "cancelled").length,
    completed: tasks.filter((task) => task.status === "done").length,
    total: tasks.length,
    paused: value.paused ?? false,
    userPaused: value.userPaused ?? value.paused ?? false,
    blockedOnLlmConfig: value.blockedOnLlmConfig ?? false,
    workerOnline: worker.workerOnline,
    workerUnavailable: worker.workerUnavailable ?? false,
    inboxCorrupt: worker.inboxCorrupt ?? worker.inbox?.corrupt ?? false,
  }
}

export function clearQueueState(): void { clearQueueView() }
/** Historical name: project switching now only detaches the read-only view. */
export async function pauseQueue(): Promise<void> { clearQueueView() }
export async function restoreQueue(projectId: string, _projectPath: string): Promise<void> {
  await attachQueueView(projectId)
}

/**
 * Reject destructive batch steps when the background worker is known to be
 * unable to apply the queued command. The command endpoint can durably accept
 * an enqueue while the worker is offline, but callers that delete derived
 * data first must not proceed on that basis.
 */
export async function ensureIngestWorkerReady(projectId: string): Promise<void> {
  const result = await fetchIngestResource<{
    status: {
      workerOnline?: boolean
      workerUnavailable?: boolean
      unavailableReason?: string | null
      inboxCorrupt?: boolean
      inbox?: { corrupt?: boolean; error?: string | null }
      queueCorrupt?: boolean
      queueError?: string | null
      error?: string | null
    }
  }>(projectId, "status")
  const status = result.status ?? {}
  if (status.workerUnavailable) {
    throw new Error(status.unavailableReason || "Background ingest worker is unavailable")
  }
  if (!status.workerOnline) {
    throw new Error("Background ingest worker is offline; wait for it to reconnect and try again")
  }
  if (status.inboxCorrupt || status.inbox?.corrupt) {
    throw new Error(status.inbox?.error || "The ingest command inbox is corrupt")
  }
  if (status.queueCorrupt) {
    throw new Error(status.queueError || "The project ingest queue snapshot is corrupt")
  }
  if (status.error) throw new Error(status.error)
}

async function enqueue(projectId: string, files: Array<{ sourcePath: string; folderContext: string }>): Promise<string[]> {
  if (files.length === 0) return []
  const before = await readQueueSnapshot(projectId)
  const proposedIds = new Map<string, string>()
  const requested = files.map((file) => {
    const source = file.sourcePath.replace(/\\/g, "/")
    const existing = before.tasks.find((task) => rawTaskKind(task) === "ingest"
      && sameSource(rawIngestSource(task), source)
      && ["pending", "failed", "cancelled"].includes(task.status))
    const id = existing?.id ?? proposedIds.get(source) ?? randomUUID()
    proposedIds.set(source, id)
    return {
      id,
      source,
      input: {
        id,
        kind: "ingest" as const,
        payload: { sourcePath: file.sourcePath, folderContext: file.folderContext ?? "" },
      },
    }
  })
  const receipt = await sendIngestCommand(projectId, { type: "enqueue", tasks: requested.map((entry) => entry.input) })
  // Offline enqueue is intentionally accepted into the durable inbox for
  // non-destructive callers; there is no worker application to wait for.
  const workerKnownOffline = projectId === getViewedProjectId()
    && getIngestWorkerStatus().workerOnline === false
  let confirmed: QueueSnapshot | undefined
  if (!workerKnownOffline) {
    // waitForIngestCommand always tags its pending error with the requested
    // command ID, so there is nothing to rewrite before rethrowing.
    confirmed = await waitForIngestCommand(projectId, receipt.commandId, 15_000)
  }
  if (projectId === getViewedProjectId()) {
    await refreshQueueView().catch((error) => console.warn("[Ingest view] accepted enqueue; refresh failed", error))
  }
  const tasks = confirmed?.tasks ?? (projectId === getViewedProjectId() ? getRawQueueSnapshot().tasks : before.tasks)
  return requested.map((entry) => tasks.find((task) => task.id === entry.id)?.id
    ?? tasks.find((task) => rawTaskKind(task) === "ingest"
      && sameSource(rawIngestSource(task), entry.source)
      && ["pending", "failed", "cancelled"].includes(task.status))?.id ?? entry.id)
}

export async function enqueueIngest(projectId: string, sourcePath: string, folderContext = ""): Promise<string> {
  const [id] = await enqueueBatch(projectId, [{ sourcePath, folderContext }])
  return id
}
export async function enqueueBatch(projectId: string, files: Array<{ sourcePath: string; folderContext: string }>): Promise<string[]> {
  if (projectId !== activeProject()) throw new Error(`enqueueBatch: project ${projectId} is not the active project`)
  return enqueue(projectId, files)
}
export async function enqueueInactiveProjectBatch(projectId: string, _projectPath: string, files: Array<{ sourcePath: string; folderContext: string }>): Promise<string[]> {
  return enqueue(projectId, files)
}

/**
 * Queue a review-rebuild task for a snapshot of selected pending items.
 * Single-flight: an existing pending/failed task is reused; a processing task
 * rejects the new request (the engine also refuses a second concurrent row).
 */
export async function enqueueReviewRebuild(
  projectId: string,
  items: readonly ReviewRebuildSnapshotItem[],
): Promise<string> {
  if (projectId !== activeProject()) {
    throw new Error(`enqueueReviewRebuild: project ${projectId} is not the active project`)
  }
  if (items.length === 0) throw new Error("enqueueReviewRebuild: at least one review item is required")
  const before = await readQueueSnapshot(projectId)
  const existing = before.tasks.find((task) => rawTaskKind(task) === "review-rebuild"
    && ["pending", "processing", "failed", "cancelled"].includes(task.status))
  if (existing?.status === "processing") {
    throw new Error("A review rebuild task is already running for this project")
  }
  const id = existing?.id ?? randomUUID()
  const payload: ReviewRebuildPayload = {
    items: items.map((item) => ({
      id: item.id,
      type: item.type,
      title: item.title,
      description: item.description,
      ...(item.affectedPages ? { affectedPages: [...item.affectedPages] } : {}),
    })),
  }
  const task: QueueTaskInput = { id, kind: "review-rebuild", payload }
  const receipt = await sendIngestCommand(projectId, { type: "enqueue", tasks: [task] })
  const workerKnownOffline = projectId === getViewedProjectId()
    && getIngestWorkerStatus().workerOnline === false
  if (!workerKnownOffline) await waitForIngestCommand(projectId, receipt.commandId, 15_000)
  if (projectId === getViewedProjectId()) {
    await refreshQueueView().catch((error) => console.warn("[Ingest view] accepted enqueue; refresh failed", error))
  }
  return id
}

function isRestartable(task: IngestTask): boolean {
  return task.status === "failed" || task.status === "cancelled"
    || (task.status === "pending" && isLlmBlockedError(task.error))
}

export async function retryTask(taskId: string): Promise<void> { await retryTasks([taskId]) }
export async function retryTasks(taskIds: readonly string[]): Promise<number> {
  const ids = eligible(taskIds, isRestartable)
  if (ids.length) await command({ type: "retry", taskIds: ids })
  return ids.length
}
export async function retryAllFailedTasks(): Promise<number> {
  const count = getQueueSummary().failed
  if (count) await command({ type: "retryAllFailed" })
  return count
}
export async function retryAllStoppedTasks(): Promise<number> {
  return retryTasks(getQueue().filter(isRestartable).map((task) => task.id))
}
export async function reingestTask(taskId: string): Promise<boolean> {
  const task = getQueue().find((candidate) => candidate.id === taskId)
  if (!task || task.kind !== "ingest" || !["done", "failed", "cancelled"].includes(task.status)) return false
  await command({ type: "reingest", taskId })
  return true
}
export async function movePendingTask(taskId: string, direction: "up" | "down"): Promise<boolean> {
  const pending = getQueue().filter((task) => task.kind === "ingest" && task.status === "pending")
  const index = pending.findIndex((task) => task.id === taskId)
  if (index < 0) return false
  const target = index + (direction === "up" ? -1 : 1)
  if (target < 0 || target >= pending.length) return false
  await command({ type: "move", taskId, toIndex: getQueue().findIndex((task) => task.id === pending[target].id) })
  return true
}

function eligible(ids: readonly string[], predicate: (task: IngestTask) => boolean): string[] {
  const requested = new Set(ids)
  return getQueue().filter((task) => requested.has(task.id) && predicate(task)).map((task) => task.id)
}
export function hasActiveRun(taskId: string): boolean {
  return getQueue().some((task) => task.id === taskId && task.status === "processing")
}
export function retainQueuedSelection(selected: Set<string>, tasks: readonly IngestTask[]): Set<string> {
  const live = new Set(tasks.filter((task) => task.kind === "ingest").map((task) => task.id))
  const next = new Set([...selected].filter((id) => live.has(id)))
  return next.size === selected.size ? selected : next
}
export async function cancelTask(taskId: string): Promise<void> { await cancelTasks([taskId]) }
export async function cancelTasks(taskIds: readonly string[]): Promise<number> {
  const ids = eligible(taskIds, (task) => task.status === "pending" || task.status === "processing")
  if (!ids.length) return 0
  const projectId = activeProject()
  const receipt = await sendIngestCommand(projectId, { type: "cancel", taskIds: ids })
  await waitForIngestCommand(projectId, receipt.commandId)
  return ids.length
}
export async function cancelAllTasks(): Promise<number> {
  const projectId = activeProject()
  const count = getQueue().filter((task) => task.status === "pending" || task.status === "processing").length
  const receipt = await sendIngestCommand(projectId, { type: "cancelAll" })
  await waitForIngestCommand(projectId, receipt.commandId)
  return count
}
export async function removeTasks(taskIds: readonly string[]): Promise<number> {
  const ids = eligible(taskIds, (task) => task.kind === "ingest" && (task.status === "failed" || task.status === "cancelled"))
  if (!ids.length) return 0
  const projectId = activeProject()
  const receipt = await sendIngestCommand(projectId, { type: "remove", taskIds: ids })
  await waitForIngestCommand(projectId, receipt.commandId)
  return ids.length
}
export async function removeTask(taskId: string): Promise<boolean> { return (await removeTasks([taskId])) === 1 }
export async function clearCompletedTasks(): Promise<void> {
  if (getQueue().some((task) => ["done", "failed", "cancelled"].includes(task.status))) await command({ type: "clearCompleted" })
}

function sameSource(first: string, second: string): boolean {
  const a = first.replace(/\\/g, "/").replace(/\/+$/, "")
  const b = second.replace(/\\/g, "/").replace(/\/+$/, "")
  return a === b || a.endsWith(`/${b}`) || b.endsWith(`/${a}`)
}
export async function discardTasksForSources(sourcePaths: readonly string[]): Promise<number> {
  return discardInactiveProjectTasksForSources(activeProject(), "", sourcePaths)
}
export async function discardInactiveProjectTasksForSources(projectId: string, _projectPath: string, sourcePaths: readonly string[]): Promise<number> {
  if (!sourcePaths.length) return 0
  const value = await readQueueSnapshot(projectId)
  const ids = value.tasks.filter((task) => rawTaskKind(task) === "ingest"
    && sourcePaths.some((source) => sameSource(rawIngestSource(task), source))).map((task) => task.id)
  if (!ids.length) return 0
  // Cancellation must complete before removal or source deletion can proceed.
  const cancelled = await sendIngestCommand(projectId, { type: "cancel", taskIds: ids })
  await waitForIngestCommand(projectId, cancelled.commandId)
  const removed = await sendIngestCommand(projectId, { type: "remove", taskIds: ids })
  await waitForIngestCommand(projectId, removed.commandId)
  return ids.length
}

/** User-initiated output cleanup; never used to execute ingest in the browser. */
export async function cleanupWrittenFiles(projectPath: string, filePaths: string[]): Promise<void> {
  const { cascadeDeleteWikiPage } = await import("./wiki-page-delete")
  for (const filePath of filePaths) {
    const relative = filePath.replace(/\\/g, "/").replace(`${projectPath.replace(/\\/g, "/")}/`, "")
    if (/(?:^|\/)wiki\/(index|log|overview)\.md$/.test(relative)) continue
    const fullPath = /^(?:[A-Za-z]:|\/)/.test(filePath) ? filePath : `${projectPath}/${filePath}`
    try { await cascadeDeleteWikiPage(projectPath, fullPath) } catch { /* Already removed. */ }
  }
}

// Retained for callers that display retry policy; scheduling lives in core.
export const MAX_RETRIES = 3
export function backoffDelayMs(retryAttempt: number, random: () => number = Math.random): number {
  const base = 3_000 * 2 ** (retryAttempt - 1)
  return base + (random() * 2 - 1) * base * 0.5
}
