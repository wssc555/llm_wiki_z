import { listen } from "./transport"
import { fetchIngestResource } from "./ingest-queue-commands"
import { getBackendConnectionSnapshot } from "./backend-connection"
import type { QueueTask } from "./task-queue-core"
import { useTaskTraceStore, replayIngestTraceEvent } from "@/stores/task-trace-store"

export interface QueueSnapshot {
  version?: number
  revision: number
  tasks: QueueTask[]
  paused?: boolean
  userPaused?: boolean
  blockedOnLlmConfig?: boolean
  workerLimit?: number
  appliedCommandIds?: string[]
}

const REFRESH_POLL_MS = 5_000 // Compensating poll while the SSE stream is down
const REFRESH_POLL_STREAM_MS = 30_000 // SSE pushes updates when open; idle only needs a slow backstop
const REFRESH_HIDDEN_MS = 1_000 // Retry while hidden so refresh resumes promptly
export interface IngestWorkerStatus {
  workerOnline?: boolean
  workerUnavailable?: boolean
  inboxCorrupt?: boolean
  paused?: boolean
  blockedOnLlmConfig?: boolean
  instanceId?: string
  generation?: number
  serverInstanceId?: string
  inbox?: { corrupt?: boolean }
}

let projectId: string | null = null
let epoch = 0
let snapshot: QueueSnapshot = { revision: -1, tasks: [] }
let status: IngestWorkerStatus = {}
let timer: ReturnType<typeof setTimeout> | undefined
let unlisteners: Array<() => void> = []
let refreshInFlight: Promise<void> | undefined
const listeners = new Set<(tasks: readonly QueueTask[]) => void>()

function notify(): void {
  for (const listener of listeners) {
    try { listener(snapshot.tasks.map((task) => ({ ...task }))) }
    catch (error) { console.warn("[Ingest view] subscriber failed", error) }
  }
}

export function getQueueSnapshot(): QueueSnapshot { return snapshot }
export function getIngestWorkerStatus(): IngestWorkerStatus { return status }
export function getViewedProjectId(): string | null { return projectId }

export function subscribeQueueSnapshot(listener: (tasks: readonly QueueTask[]) => void): () => void {
  listeners.add(listener)
  listener(snapshot.tasks.map((task) => ({ ...task })))
  return () => { listeners.delete(listener) }
}

export async function readQueueSnapshot(id: string): Promise<QueueSnapshot> {
  const result = await fetchIngestResource<{ queue: QueueSnapshot | QueueTask[] }>(id, "queue")
  const value = result.queue
  if (Array.isArray(value)) return { revision: 0, tasks: value }
  return { ...value, revision: value.revision ?? 0, tasks: value.tasks ?? [] }
}

export async function refreshQueueView(): Promise<void> {
  if (!projectId) return
  if (refreshInFlight) return refreshInFlight
  const id = projectId
  const started = epoch
  const operation = (async () => {
    const [queueResult, statusResult] = await Promise.allSettled([
      readQueueSnapshot(id),
      fetchIngestResource<{ status: IngestWorkerStatus }>(id, "status"),
    ])
    if (started !== epoch || projectId !== id) return
    if (statusResult.status === "fulfilled") status = statusResult.value.status
    else status = { ...status, workerOnline: false }
    if (queueResult.status === "fulfilled") {
      const next = queueResult.value
      if (next.revision >= snapshot.revision) {
        const nextTasks = next.tasks.filter((task) => !task.projectId || task.projectId === id)
        const nextIds = new Set(nextTasks.map((task) => task.id))
        const completed = snapshot.tasks.filter((task) => task.status === "done" && !nextIds.has(task.id))
        snapshot = { ...next, tasks: [...nextTasks, ...completed] }
        useTaskTraceStore.getState().retainTasks(new Set(snapshot.tasks.map((task) => task.id)))
      }
    }
    notify()
    if (queueResult.status === "rejected") throw queueResult.reason
  })()
  refreshInFlight = operation
  try { await operation }
  finally { if (refreshInFlight === operation) refreshInFlight = undefined }
}

/**
 * Rehydrate full trace snapshots cached by the server for the current project.
 * On a page refresh the in-memory trace store starts empty while the persisted
 * queue still shows `processing` tasks; without this replay the detail panel
 * would claim "task has not started" for a task that is actively running.
 */
async function replayTraces(id: string): Promise<void> {
  try {
    const result = await fetchIngestResource<{ traces: Record<string, unknown>[] }>(id, "traces")
    for (const payload of result.traces ?? []) {
      // Re-check live state per payload: an SSE event may have delivered a
      // newer snapshot while this loop was running — never regress it.
      const taskId = payload.taskId
      if (
        payload.projectId === id &&
        typeof taskId === "string" &&
        !useTaskTraceStore.getState().traces[taskId]
      ) {
        replayIngestTraceEvent(payload)
      }
    }
  } catch (error) {
    console.warn("[Ingest view] trace replay failed", error)
  }
}

/** Detaching a browser view has no effect on background execution. */
export function clearQueueView(): void {
  epoch++
  projectId = null
  clearTimeout(timer)
  timer = undefined
  for (const unlisten of unlisteners) unlisten()
  unlisteners = []
  refreshInFlight = undefined
  snapshot = { revision: -1, tasks: [] }
  status = {}
  useTaskTraceStore.getState().clear()
  notify()
}

export async function attachQueueView(id: string): Promise<void> {
  clearQueueView()
  projectId = id
  const started = epoch
  const refresh = () => { void refreshQueueView().catch((error) => console.warn("[Ingest view] refresh failed", error)) }
  const belongs = (payload: Record<string, unknown>) => started === epoch && payload.projectId === id
  try {
    for (const name of ["ingest://queue-updated", "ingest://status", "ingest://trace"]) {
      const unlisten = await listen<Record<string, unknown>>(name, ({ payload }) => {
        if (!belongs(payload)) return
        if (name === "ingest://trace") replayIngestTraceEvent(payload)
        if (name === "ingest://queue-updated") {
          const next = (payload.queue ?? payload) as unknown as QueueSnapshot
          if (Array.isArray(next.tasks) && next.revision >= snapshot.revision) {
            snapshot = { ...next, tasks: next.tasks.filter((task) => !task.projectId || task.projectId === id) }
            useTaskTraceStore.getState().retainTasks(new Set(snapshot.tasks.map((task) => task.id)))
            notify()
          }
        }
        if (name !== "ingest://trace") refresh()
      })
      if (started !== epoch) { unlisten(); return }
      unlisteners.push(unlisten)
    }
  } catch (error) {
    if (started === epoch) {
      for (const unlisten of unlisteners) unlisten()
      unlisteners = []
    }
    throw error
  }
  if (started !== epoch) return
  scheduleNextRefresh()
  await refreshQueueView()
  if (started === epoch) await replayTraces(id)
}

/**
 * One compensating poll when the SSE event stream cannot be trusted as the
 * only update path. While the stream is open a healthy cadence is a slow
 * backstop; while the tab is hidden nobody watches the panel, so the request
 * is skipped and retried on the 1s cadence until visibility returns.
 */
function scheduleNextRefresh(): void {
  if (projectId === null) return
  const hidden = typeof document !== "undefined" && document.hidden
  const delay = hidden
    ? REFRESH_HIDDEN_MS
    : getBackendConnectionSnapshot().streamStatus === "open"
      ? REFRESH_POLL_STREAM_MS
      : REFRESH_POLL_MS
  timer = setTimeout(() => {
    // scheduleNextRefresh() re-checks projectId, so a cleared view stops here.
    scheduleNextRefresh()
    if (projectId === null) return
    if (typeof document !== "undefined" && document.hidden) return
    void refreshQueueView().catch((error) =>
      console.warn("[Ingest view] refresh failed", error),
    )
  }, delay)
}

export class IngestCommandPendingError extends Error {
  readonly commandId: string
  readonly pendingTasks: readonly QueueTask[]

  constructor(commandId: string, pendingTasks: readonly QueueTask[] = []) {
    super(
      `The ingest command was accepted (${commandId}), but the ingest worker has not `
      + "applied the command; background work may still be active",
    )
    this.name = "IngestCommandPendingError"
    this.commandId = commandId
    this.pendingTasks = pendingTasks
  }
}

/** Wait for worker application, rather than an optimistic local edit. */
export async function waitForIngestCommand(
  id: string,
  commandId: string,
  timeoutMs = 30_000,
): Promise<QueueSnapshot> {
  const deadline = Date.now() + timeoutMs
  let latest: QueueSnapshot | undefined
  let lastRefreshAt = 0
  while (Date.now() < deadline) {
    latest = await readQueueSnapshot(id)
    if (latest.appliedCommandIds?.includes(commandId)) {
      if (id === projectId) await refreshQueueView()
      return latest
    }
    // Visibility refresh at 1Hz instead of on every 150ms receipt poll.
    if (id === projectId && Date.now() - lastRefreshAt >= 1_000) {
      lastRefreshAt = Date.now()
      await refreshQueueView()
    }
    await new Promise((resolve) => setTimeout(resolve, 150))
  }
  if (id === projectId) await refreshQueueView().catch(() => {})
  throw new IngestCommandPendingError(commandId, latest?.tasks ?? [])
}
