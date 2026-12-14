import { readFile, writeFile } from "@/commands/fs"
import { autoIngest } from "./ingest"
import { normalizePath, isAbsolutePath } from "@/lib/path-utils"
import { getProjectPathById } from "@/lib/project-identity"
import { hasUsableLlm } from "@/lib/has-usable-llm"
import { getTaskLlmConfig } from "@/lib/llm-task-routing"
import { IngestCommitCoordinator } from "@/lib/ingest-commit-coordinator"
import { clampUserConcurrency } from "@/lib/concurrency-limits"
import { withProjectLock } from "@/lib/project-mutex"
import { useTaskTraceStore } from "@/stores/task-trace-store"

// ── Types ─────────────────────────────────────────────────────────────────

export interface IngestTask {
  id: string
  /** Stable project UUID (see project-identity.ts). Prefer this to
   *  `projectPath` because the filesystem location can change — tasks
   *  look up the current path via the registry at run time. */
  projectId: string
  sourcePath: string  // relative to project: "raw/sources/folder/file.pdf"
  folderContext: string  // e.g. "AI-Research > papers" or ""
  status: "pending" | "processing" | "done" | "failed" | "cancelled"
  addedAt: number
  error: string | null
  /** Number of retries already scheduled/performed (0 = still on the initial
   *  attempt). Semantic change: this used to count failures, so `3` meant
   *  "gave up after three failures". It now counts retries, so a task gets
   *  `MAX_RETRIES` retries on top of the initial attempt. */
  retryCount: number
  /** Wiki files written when the task succeeded. Session-only: `done`
   *  tasks are never persisted, so this dies with the session. */
  writtenFiles?: string[]
  /** Completion timestamp (ms). Session-only, see {@link writtenFiles}. */
  completedAt?: number
  /** Earliest time (ms) a pending task may be scheduled again. Only held by
   *  pending tasks waiting out an exponential-backoff retry; persisted with
   *  the queue so a restart does not collapse the backoff. */
  retryAt?: number
}

// ── State ─────────────────────────────────────────────────────────────────

let queue: IngestTask[] = []
type QueueListener = (tasks: readonly IngestTask[]) => void
const queueListeners = new Set<QueueListener>()

/** Finished (`done`) tasks deliberately STAY inside `queue` so the dock can
 *  render each row at its enqueue position (green check + "done" tag + hover
 *  details) instead of sinking to the bottom of an `addedAt` sort. They are
 *  session-only: `saveQueue` filters them out, so they never round-trip
 *  through disk. Sorting the queue array is therefore never needed — display
 *  order IS scheduling order, and `movePendingTask` swaps stay visible. */
export function getCompletedTasks(): readonly IngestTask[] {
  return queue.filter((task) => task.status === "done")
}

function notifyQueueListeners(): void {
  const snapshot = queue.map((task) => ({ ...task }))
  for (const listener of queueListeners) {
    try {
      listener(snapshot)
    } catch (err) {
      console.warn("[Ingest Queue] Queue subscriber failed:", err)
    }
  }
}

export function subscribeIngestQueue(listener: QueueListener): () => void {
  queueListeners.add(listener)
  try {
    listener(queue.map((task) => ({ ...task })))
  } catch (err) {
    console.warn("[Ingest Queue] Queue subscriber failed:", err)
  }
  return () => queueListeners.delete(listener)
}
interface ActiveIngestRun {
  taskId: string
  epoch: number
  controller: AbortController
  writtenFiles: string[]
  releaseCommitTurn: () => void
  commitActive: boolean
  completion: Promise<void>
}

const activeRuns = new Map<string, ActiveIngestRun>()
let commitCoordinator = new IngestCommitCoordinator()
let workerLimit = 1
let scheduling = false
let queueEpoch = 0
/** User-controlled pause. When true, processNext stops handing pending
 *  tasks to the LLM. If a task is in flight, pauseProcessing aborts it
 *  and returns it to pending so token spend stops promptly. The drain-
 *  sweep (also an LLM call) is suppressed too, which is intentional.
 *  In-memory only: not persisted, reset to false on restoreQueue and
 *  clearQueueState. */
let paused = false
/** Pending work is blocked until the ingest model is configured. */
let blockedOnLlmConfig = false
/** UUID of the currently-active project. Used as a stale-context guard
 *  in processNext: if this changes mid-ingest (user switched projects),
 *  the orphaned runner bails instead of writing to the old project. */
let currentProjectId = ""
/** Cached filesystem path of the currently-active project. Kept in lock-
 *  step with `currentProjectId` by pauseQueue / restoreQueue so sync
 *  callers (saveQueue, cancelTask, etc.) don't need a registry lookup. */
let currentProjectPath = ""
/** Task runs cancelled while still inside autoIngest. This is separate from
 * the persisted task status because the user may restart a retained task
 * before the old run observes its AbortSignal. In that case the old output
 * must still be discarded before the restarted pending task can run. */
let cancelledInFlightTaskIds = new Set<string>()
// Track whether any task has been processed since the last drain.
// Prevents the sweep from running on every idle/no-op call.
let processedSinceDrain = false
// Abort controller for the review-sweep LLM call so switching projects
// cancels a long-running judgment instead of burning tokens.
let sweepAbortController: AbortController | null = null
let inactiveQueueWrite: Promise<void> = Promise.resolve()
interface QueueWriteRequest {
  path: string
  snapshot: string
  resolve: () => void
}
const pendingActiveQueueWrites: QueueWriteRequest[] = []
let activeQueueWriteRunning = false
let activeQueueWriteEpoch = 0

function resetQueueAccounting(): void {
  // A brand-new batch means the previous batch's finished rows should not
  // linger in the dock forever. Done rows live inside `queue` (session-only,
  // filtered from disk), so dropping them here is the whole reset.
  queue = queue.filter((task) => task.status !== "done")
}

/** Drop session-only completion data when a task goes back to work, so a
 *  stale "done" tooltip can never describe the current attempt. */
function clearCompletionData(task: IngestTask): void {
  delete task.writtenFiles
  delete task.completedAt
}

/** Forget a finished row for a source that is being queued again, so the
 *  dock shows only the fresh task (pushed below) — not a stale "done" row
 *  plus a duplicate pending row for the same source. */
function forgetCompletedForSource(projectId: string, sourcePath: string): void {
  queue = queue.filter(
    (task) =>
      !(task.status === "done" &&
        task.projectId === projectId &&
        sameQueuedSourcePath(task.sourcePath, sourcePath)),
  )
}

export function setIngestWorkerLimit(limit: number): void {
  workerLimit = clampUserConcurrency(limit)
  if (currentProjectId && !paused) processNext(currentProjectId)
}

export function getIngestWorkerLimit(): number {
  return workerLimit
}

// ── Persistence ───────────────────────────────────────────────────────────

function queueFilePath(projectPath: string): string {
  return `${normalizePath(projectPath)}/.llm-wiki/ingest-queue.json`
}

async function saveQueue(projectPath: string): Promise<void> {
  // Capture the snapshot now, then serialize writes so an older async write
  // can never land after a newer queue state.
  const toSave = queue.filter((t) => t.status !== "done")
  notifyQueueListeners()
  const snapshot = JSON.stringify(toSave, null, 2)
  await new Promise<void>((resolve) => {
    pendingActiveQueueWrites.push({
      path: queueFilePath(projectPath),
      snapshot,
      resolve,
    })
    void drainActiveQueueWrites()
  })
}

async function drainActiveQueueWrites(): Promise<void> {
  if (activeQueueWriteRunning) return
  const request = pendingActiveQueueWrites.shift()
  if (!request) return
  const epoch = activeQueueWriteEpoch
  activeQueueWriteRunning = true
  try {
    await writeFile(request.path, request.snapshot)
  } catch {
    // Queue persistence is best-effort; the in-memory queue remains authoritative.
  } finally {
    request.resolve()
    if (epoch === activeQueueWriteEpoch) {
      activeQueueWriteRunning = false
      void drainActiveQueueWrites()
    }
  }
}

async function loadQueue(projectPath: string, projectId: string): Promise<IngestTask[]> {
  try {
    const raw = await readFile(queueFilePath(projectPath))
    const tasks = JSON.parse(raw) as IngestTask[]
    // Backfill projectId for tasks persisted before the field existed.
    // Files live inside a specific project, so every task in this file
    // belongs to `projectId` regardless of what's on disk.
    return tasks.map((t) => ({
      ...t,
      projectId: t.projectId ?? projectId,
    }))
  } catch {
    return []
  }
}

// ── Queue Operations ──────────────────────────────────────────────────────

function generateId(): string {
  return `ingest-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
}

function normalizeSourcePathForQueue(sourcePath: string): string {
  const normalized = normalizePath(sourcePath)
  if (currentProjectPath && normalized.startsWith(`${currentProjectPath}/`)) {
    return normalized.slice(currentProjectPath.length + 1)
  }
  return normalized
}

function sameQueuedSourcePath(a: string, b: string): boolean {
  return normalizeSourcePathForQueue(a) === normalizeSourcePathForQueue(b)
}

function isStructuralWikiPath(filePath: string): boolean {
  const normalized = normalizePath(filePath)
  return (
    normalized.endsWith("/wiki/index.md") ||
    normalized.endsWith("/wiki/log.md") ||
    normalized.endsWith("/wiki/overview.md") ||
    normalized === "wiki/index.md" ||
    normalized === "wiki/log.md" ||
    normalized === "wiki/overview.md"
  )
}

function upsertQueuedIngestTask(
  projectId: string,
  sourcePath: string,
  folderContext: string,
): string {
  // No unfinished work in flight? This is the start of a brand-new batch:
  // drop the previous batch's finished rows (see resetQueueAccounting).
  if (!queue.some((task) => task.status !== "done") && activeRuns.size === 0) {
    resetQueueAccounting()
  }
  const normalizedSourcePath = normalizeSourcePathForQueue(sourcePath)
  const pendingOrStopped = queue.find((t) =>
    t.projectId === projectId &&
    (t.status === "pending" || t.status === "failed" || t.status === "cancelled") &&
    sameQueuedSourcePath(t.sourcePath, normalizedSourcePath)
  )

  if (pendingOrStopped) {
    pendingOrStopped.sourcePath = normalizedSourcePath
    pendingOrStopped.folderContext = folderContext || pendingOrStopped.folderContext
    pendingOrStopped.status = "pending"
    pendingOrStopped.error = null
    pendingOrStopped.retryCount = 0
    pendingOrStopped.retryAt = undefined
    clearCompletionData(pendingOrStopped)
    return pendingOrStopped.id
  }

  const processingTask = queue.find((t) =>
    t.projectId === projectId &&
    t.status === "processing" &&
    sameQueuedSourcePath(t.sourcePath, normalizedSourcePath)
  )
  const pendingRerun = processingTask
    ? queue.find((t) =>
        t.projectId === projectId &&
        t.status === "pending" &&
        sameQueuedSourcePath(t.sourcePath, normalizedSourcePath)
      )
    : null

  if (pendingRerun) {
    return pendingRerun.id
  }

  const task: IngestTask = {
    id: generateId(),
    projectId,
    sourcePath: normalizedSourcePath,
    folderContext,
    status: "pending",
    addedAt: Date.now(),
    error: null,
    retryCount: 0,
  }
  queue.push(task)
  forgetCompletedForSource(projectId, normalizedSourcePath)
  return task.id
}

/**
 * Explicitly delete wiki files and their matching LanceDB chunks.
 *
 * Cancellation deliberately does not call this helper: written paths may be
 * pre-existing pages merged in place, and deleting them without snapshots
 * would destroy user data.
 *
 * Per-file errors are swallowed (best-effort cleanup) — a missing
 * file or LanceDB unavailable shouldn't abort the caller's cleanup flow.
 * Structural pages (index/log/overview) aren't embedded, so the
 * cascade no-ops for them.
 */
export async function cleanupWrittenFiles(
  projectPath: string,
  filePaths: string[],
): Promise<void> {
  const { cascadeDeleteWikiPage } = await import("@/lib/wiki-page-delete")
  for (const filePath of filePaths) {
    if (isStructuralWikiPath(filePath)) continue
    const fullPath = isAbsolutePath(filePath)
      ? normalizePath(filePath)
      : `${projectPath}/${filePath}`
    try {
      await cascadeDeleteWikiPage(projectPath, fullPath)
    } catch {
      // file may not exist / lancedb unavailable — non-critical
    }
  }
}

/**
 * Add a file to the ingest queue. The project MUST be the currently-
 * active project — switching first is a prerequisite. Returns the new
 * task's id.
 */
export async function enqueueIngest(
  projectId: string,
  sourcePath: string,
  folderContext: string = "",
): Promise<string> {
  if (!currentProjectId || currentProjectId !== projectId) {
    throw new Error(
      `enqueueIngest: project ${projectId} is not the active project (current: ${currentProjectId || "<none>"})`,
    )
  }

  const id = upsertQueuedIngestTask(projectId, sourcePath, folderContext)
  await saveQueue(currentProjectPath)

  processNext(currentProjectId)

  return id
}

/**
 * Add multiple files to the queue at once. Same active-project
 * requirement as enqueueIngest.
 */
export async function enqueueBatch(
  projectId: string,
  files: Array<{ sourcePath: string; folderContext: string }>,
): Promise<string[]> {
  if (!currentProjectId || currentProjectId !== projectId) {
    throw new Error(
      `enqueueBatch: project ${projectId} is not the active project (current: ${currentProjectId || "<none>"})`,
    )
  }

  const ids: string[] = []
  for (const file of files) {
    ids.push(upsertQueuedIngestTask(projectId, file.sourcePath, file.folderContext))
  }

  await saveQueue(currentProjectPath)
  console.log(`[Ingest Queue] Enqueued ${files.length} files`)
  processNext(currentProjectId)

  return ids
}

/**
 * Persist ingest work for a project that is not currently open. No model work
 * starts here; restoreQueue starts these marked tasks when the project is next
 * opened. This keeps background folder monitoring project-isolated.
 */
export async function enqueueInactiveProjectBatch(
  projectId: string,
  projectPath: string,
  files: Array<{ sourcePath: string; folderContext: string }>,
): Promise<string[]> {
  if (currentProjectId === projectId) {
    return enqueueBatch(projectId, files)
  }

  const pp = normalizePath(projectPath)
  const ids: string[] = []
  let written = false
  const operation = inactiveQueueWrite.then(async () => {
    // restoreQueue sets currentProjectId before waiting for this write. If the
    // user opened this project meanwhile, leave queuing to the active scanner
    // instead of racing its in-memory queue with a stale disk snapshot.
    if (currentProjectId === projectId) return
    const persisted = await loadQueue(pp, projectId)
    if (currentProjectId === projectId) return
    for (const file of files) {
      const normalizedSourcePath = normalizePath(file.sourcePath)
      const sourcePath = normalizedSourcePath.startsWith(`${pp}/`)
        ? normalizedSourcePath.slice(pp.length + 1)
        : normalizedSourcePath
      const existing = persisted.find((task) =>
        task.projectId === projectId &&
        task.status !== "done" &&
        normalizePath(task.sourcePath) === sourcePath
      )
      if (existing) {
        existing.status = "pending"
        existing.error = null
        existing.retryCount = 0
        existing.retryAt = undefined
        existing.folderContext = file.folderContext || existing.folderContext
        ids.push(existing.id)
        continue
      }
      const task: IngestTask = {
        id: generateId(),
        projectId,
        sourcePath,
        folderContext: file.folderContext,
        status: "pending",
        addedAt: Date.now(),
        error: null,
        retryCount: 0,
      }
      persisted.push(task)
      ids.push(task.id)
    }
    await writeFile(queueFilePath(pp), JSON.stringify(persisted, null, 2))
    written = true
  })
  // Keep the serialization chain usable after an I/O failure while still
  // returning the failure to this caller.
  inactiveQueueWrite = operation.catch((err) => {
    console.warn("[Ingest Queue] Failed to persist inactive-project tasks:", err)
  })
  await operation
  return written ? ids : []
}

/**
 * Remove persisted ingest work for deleted sources in an inactive project.
 * If the project becomes active while the background scan is running, defer
 * to the in-memory queue instead of overwriting its newer disk snapshot.
 */
export async function discardInactiveProjectTasksForSources(
  projectId: string,
  projectPath: string,
  sourcePaths: readonly string[],
): Promise<number> {
  if (sourcePaths.length === 0) return 0
  if (currentProjectId === projectId) return discardTasksForSources(sourcePaths)

  const pp = normalizePath(projectPath)
  const normalizedSources = sourcePaths.map((sourcePath) => {
    const normalized = normalizePath(sourcePath)
    return normalized.startsWith(`${pp}/`) ? normalized.slice(pp.length + 1) : normalized
  })
  let removed = 0
  const operation = inactiveQueueWrite.then(async () => {
    if (currentProjectId === projectId) {
      removed = await discardTasksForSources(normalizedSources)
      return
    }
    const persisted = await loadQueue(pp, projectId)
    if (currentProjectId === projectId) {
      removed = await discardTasksForSources(normalizedSources)
      return
    }
    const retained = persisted.filter((task) => {
      const matches = task.projectId === projectId && normalizedSources.some((sourcePath) =>
        normalizeSourcePathForQueue(task.sourcePath) === normalizeSourcePathForQueue(sourcePath)
      )
      if (matches) removed += 1
      return !matches
    })
    if (removed > 0) {
      await writeFile(queueFilePath(pp), JSON.stringify(retained, null, 2))
    }
  })
  inactiveQueueWrite = operation.catch((err) => {
    console.warn("[Ingest Queue] Failed to discard inactive-project tasks:", err)
  })
  await operation
  return removed
}

/**
 * Retry a failed or cancelled task. Only valid for stopped tasks in the
 * active project's queue.
 */
export async function retryTask(taskId: string): Promise<void> {
  const task = queue.find((t) => t.id === taskId)
  if (!task) return
  if (task.projectId !== currentProjectId) return
  if (task.status !== "failed" && task.status !== "cancelled") return

  task.status = "pending"
  task.error = null
  task.retryCount = 0
  task.retryAt = undefined
  clearCompletionData(task)
  await saveQueue(currentProjectPath)
  processNext(currentProjectId)
}

/**
 * Rerun a task from the dock's unified rerun button (design doc 需求 3).
 *
 * - `failed`/`cancelled`: straight back to pending, with `retryCount`/`retryAt`
 *   reset so a manual rerun never inherits the previous attempt's backoff.
 * - `done`: wipe the derived wiki pages + vector chunks for the SOURCE PATH
 *   (never `task.writtenFiles`, which is session-only and gone after a reload),
 *   then queue a fresh task at the tail. The finished row is dropped so the
 *   dock does not show a stale "done" row next to the new one.
 * - `pending`/`processing`: no-op. The row is already on its way, and a
 *   concurrent rerun would race the in-flight commit (`ingest-commit-coordinator`
 *   gives the run exclusive commit rights).
 *
 * Returns false when nothing was requeued (unknown/stale id, inactive project,
 * or an inert status) so the UI can stay quiet.
 */
export async function reingestTask(taskId: string): Promise<boolean> {
  const task = queue.find((t) => t.id === taskId)
  if (!task) return false
  if (task.projectId !== currentProjectId) return false
  if (task.status === "pending" || task.status === "processing") return false

  if (task.status === "failed" || task.status === "cancelled") {
    task.status = "pending"
    task.error = null
    // A manual rerun resets the backoff — it must not wait out a countdown
    // the user has already decided to override.
    task.retryCount = 0
    task.retryAt = undefined
    clearCompletionData(task)
    await saveQueue(currentProjectPath)
    processNext(currentProjectId)
    return true
  }

  // Done: clean the derived data before the fresh run can merge into it.
  // `projectId`/`projectPath` are captured up front: the wipe below (a
  // project-wide wiki scan + LanceDB deletes) can outlive a project switch,
  // and every step must keep targeting the project the task came from.
  const projectId = task.projectId
  const projectPath = currentProjectPath
  const sourcePath = task.sourcePath
  const folderContext = task.folderContext
  const fullSourcePath = isAbsolutePath(sourcePath)
    ? normalizePath(sourcePath)
    : `${projectPath}/${normalizeSourcePathForQueue(sourcePath)}`

  // Both modules import this one (directly or transitively), so they are
  // loaded lazily to keep the queue free of import cycles.
  const { runReingestTaskFlow } = await import("@/lib/source-batch-actions")
  const { deleteSourceFiles } = await import("@/lib/source-lifecycle")

  await runReingestTaskFlow([fullSourcePath], {
    deleteDerived: (paths) =>
      // Same per-project mutex the ingest commits hold (runCommit →
      // withProjectLock(pp)): the cleanup rewrites wiki/index.md and strips
      // wikilinks/related frontmatter, so racing another task's commit would
      // interleave read-modify-write cycles and lose updates.
      withProjectLock(projectPath, () =>
        deleteSourceFiles(projectPath, paths, {
          // The raw source stays on disk — only its derived data is wiped.
          fileAlreadyDeleted: true,
          logReason: "rerun ingest",
        }),
      ),
    requeue: async (paths) => {
      // The wipe can take seconds; the user may have switched projects in
      // the meantime. pauseQueue() empties the in-memory queue, so pushing
      // now would land the task in the NEW project's queue (and its disk
      // file) where processNext would never schedule it — a zombie row
      // inflating the dock badge until the next restore. Drop the rerun.
      if (currentProjectId !== projectId) return
      const queuedPath = paths[0] ?? sourcePath
      forgetCompletedForSource(projectId, queuedPath)
      upsertQueuedIngestTask(projectId, queuedPath, folderContext)
      await saveQueue(currentProjectPath)
      processNext(currentProjectId)
    },
  })

  return true
}

/** Requeue selected failed or cancelled tasks in their existing priority order. */
export async function retryTasks(taskIds: readonly string[]): Promise<number> {
  if (!currentProjectId) return 0
  const selected = new Set(taskIds)
  let requeued = 0
  for (const task of queue) {
    if (
      task.projectId !== currentProjectId ||
      !selected.has(task.id) ||
      (task.status !== "failed" && task.status !== "cancelled")
    ) continue
    task.status = "pending"
    task.error = null
    task.retryCount = 0
    task.retryAt = undefined
    clearCompletionData(task)
    requeued += 1
  }
  if (requeued === 0) return 0
  await saveQueue(currentProjectPath)
  processNext(currentProjectId)
  return requeued
}

/**
 * Retry every failed task for the active project.
 * Returns the number of tasks requeued.
 */
export async function retryAllFailedTasks(): Promise<number> {
  if (!currentProjectId) return 0

  let requeued = 0
  for (const task of queue) {
    if (task.projectId !== currentProjectId || task.status !== "failed") continue
    task.status = "pending"
    task.error = null
    task.retryCount = 0
    task.retryAt = undefined
    clearCompletionData(task)
    requeued++
  }

  if (requeued === 0) return 0

  await saveQueue(currentProjectPath)
  processNext(currentProjectId)
  return requeued
}

export async function retryAllStoppedTasks(): Promise<number> {
  return retryTasks(
    queue
      .filter(
        (task) =>
          task.projectId === currentProjectId &&
          (task.status === "failed" || task.status === "cancelled"),
      )
      .map((task) => task.id),
  )
}

/** Move a pending task one slot in queue priority without crossing active work. */
export async function movePendingTask(
  taskId: string,
  direction: "up" | "down",
): Promise<boolean> {
  const pending = queue.filter(
    (task) => task.projectId === currentProjectId && task.status === "pending",
  )
  const position = pending.findIndex((task) => task.id === taskId)
  const swapPosition = direction === "up" ? position - 1 : position + 1
  if (position < 0 || swapPosition < 0 || swapPosition >= pending.length) return false
  const firstIndex = queue.findIndex((task) => task.id === pending[position].id)
  const secondIndex = queue.findIndex((task) => task.id === pending[swapPosition].id)
  ;[queue[firstIndex], queue[secondIndex]] = [queue[secondIndex], queue[firstIndex]]
  await saveQueue(currentProjectPath)
  return true
}

/**
 * Cancel a pending or processing task. Processing work is aborted, while any
 * completed atomic page writes are preserved because they may be merges into
 * pre-existing user content.
 */
export async function cancelTask(taskId: string): Promise<void> {
  const task = queue.find((t) => t.id === taskId)
  if (!task) return
  if (task.projectId !== currentProjectId) return
  // Done rows live in the queue for in-place display; flipping one to
  // "cancelled" would corrupt the finished row the dock is showing.
  if (task.status !== "pending" && task.status !== "processing") return

  const wasProcessing = task.status === "processing"
  if (wasProcessing) {
    cancelledInFlightTaskIds.add(task.id)
    const run = activeRuns.get(task.id)
    run?.controller.abort()
  }

  task.status = "cancelled"
  task.error = null
  if (!queue.some((t) => t.status === "pending" || t.status === "processing")) {
    paused = false
  }
  await saveQueue(currentProjectPath)
  console.log(`[Ingest Queue] Cancelled and retained for restart: ${task.sourcePath}`)

  // The in-flight run owns its worker slot until it observes cancellation.
  if (!wasProcessing) processNext(currentProjectId)
}

/** Cancel selected pending/processing tasks while retaining them for restart. */
export async function cancelTasks(taskIds: readonly string[]): Promise<number> {
  const selected = new Set(taskIds)
  const targets = queue.filter(
    (task) =>
      task.projectId === currentProjectId &&
      selected.has(task.id) &&
      (task.status === "pending" || task.status === "processing"),
  )
  if (targets.length === 0) return 0
  const hadProcessingTask = targets.some((task) => task.status === "processing")
  for (const task of targets) {
    if (task.status === "processing") cancelledInFlightTaskIds.add(task.id)
  }
  for (const task of targets) {
    const run = activeRuns.get(task.id)
    run?.controller.abort()
  }
  for (const task of targets) {
    task.status = "cancelled"
    task.error = null
  }
  if (!queue.some((task) => task.status === "pending" || task.status === "processing")) {
    paused = false
  }
  await saveQueue(currentProjectPath)
  if (!hadProcessingTask) processNext(currentProjectId)
  return targets.length
}

/**
 * Drop stopped (failed/cancelled) tasks from the queue for good. Restartable
 * entries are retained until the user explicitly removes them here; pending
 * and processing tasks must be cancelled first and are skipped.
 *
 * A `cancelled` status only records that cancellation was *requested* — the
 * run keeps its worker slot until it observes the AbortSignal, and a commit
 * already past the interruptible point still runs to completion. Removing the
 * entry while that run is alive would drop the sourcePath that enqueueBatch
 * dedupes against, so re-importing the same source would mint a fresh task ID
 * that the `!activeRuns.has(task.id)` guard in processNext no longer covers.
 * The two runs cannot interleave their writes — autoIngest holds a per-source
 * project lock — but the newcomer would take a worker slot and sit in the
 * Activity Panel as "processing" while it blocks on that lock. Skip tasks with
 * a live run; they become removable once it exits.
 */
export async function removeTasks(taskIds: readonly string[]): Promise<number> {
  const selected = new Set(taskIds)
  const targets = queue.filter(
    (task) =>
      task.projectId === currentProjectId &&
      selected.has(task.id) &&
      (task.status === "failed" || task.status === "cancelled") &&
      !activeRuns.has(task.id),
  )
  if (targets.length === 0) return 0
  const doomed = new Set(targets.map((task) => task.id))
  queue = queue.filter((task) => !doomed.has(task.id))
  await saveQueue(currentProjectPath)
  return targets.length
}

/**
 * True while a run still owns this task's worker slot. Callers use it to hide
 * the remove affordance instead of offering a click that {@link removeTasks}
 * would refuse: cancellation is only *requested* synchronously, so a task can
 * read as `cancelled` for a beat while its run is still winding down.
 */
export function hasActiveRun(taskId: string): boolean {
  return activeRuns.has(taskId)
}

/**
 * Narrow a selection to the tasks the queue still holds, preserving the
 * original Set when nothing was dropped so React state keeps its identity.
 * Used after a removal rather than clearing the selection outright, because
 * {@link removeTasks} skips tasks with a live run and those rows must stay
 * selected instead of appearing to have been removed.
 */
export function retainQueuedSelection(
  selected: Set<string>,
  tasks: readonly IngestTask[],
): Set<string> {
  const live = new Set(tasks.map((task) => task.id))
  const next = new Set([...selected].filter((id) => live.has(id)))
  return next.size === selected.size ? selected : next
}

/** Single-task convenience wrapper around {@link removeTasks}. */
export async function removeTask(taskId: string): Promise<boolean> {
  return (await removeTasks([taskId])) === 1
}

/**
 * Permanently discard active-project tasks for sources that no longer exist.
 * Unlike cancelTasks, this does not retain restartable queue entries because
 * scheduled-import reconciliation has already established that the mirrored
 * source must be removed.
 */
export async function discardTasksForSources(
  sourcePaths: readonly string[],
): Promise<number> {
  const targets = queue.filter(
    (task) =>
      task.projectId === currentProjectId &&
      sourcePaths.some((sourcePath) => {
        const source = normalizeSourcePathForQueue(sourcePath)
        const queued = normalizeSourcePathForQueue(task.sourcePath)
        return (
          source === queued ||
          (isAbsolutePath(source) && !isAbsolutePath(queued) && source.endsWith(`/${queued}`)) ||
          (isAbsolutePath(queued) && !isAbsolutePath(source) && queued.endsWith(`/${source}`))
        )
      }),
  )
  if (targets.length === 0) return 0

  const targetIds = new Set(targets.map((task) => task.id))
  const hadProcessingTask = targets.some((task) => task.status === "processing")
  for (const task of targets) {
    if (task.status === "processing") cancelledInFlightTaskIds.add(task.id)
  }
  for (const task of targets) {
    const run = activeRuns.get(task.id)
    run?.controller.abort()
  }

  queue = queue.filter((task) => !targetIds.has(task.id))
  if (!queue.some((task) => task.status === "pending" || task.status === "processing")) {
    paused = false
  }
  await saveQueue(currentProjectPath)
  if (!hadProcessingTask) processNext(currentProjectId)
  return targets.length
}

/**
 * Clear all done/failed tasks from the active project's queue.
 */
export async function clearCompletedTasks(): Promise<void> {
  queue = queue.filter((t) => t.status === "pending" || t.status === "processing")
  await saveQueue(currentProjectPath)
}

/**
 * Cancel everything that's not finished in the active project's queue:
 * aborts running tasks and retains every pending + processing item as
 * cancelled so it can be restarted.
 *
 * Failed tasks are retained so the user can still see / retry them.
 * Returns the number of tasks removed from the queue.
 */
export async function cancelAllTasks(): Promise<number> {
  const hadProcessingTask = queue.some(
    (task) => task.projectId === currentProjectId && task.status === "processing",
  )
  for (const task of queue) {
    if (task.projectId === currentProjectId && task.status === "processing") {
      cancelledInFlightTaskIds.add(task.id)
    }
  }
  for (const run of activeRuns.values()) {
    run.controller.abort()
  }

  let cancelled = 0
  for (const task of queue) {
    if (task.status !== "pending" && task.status !== "processing") continue
    task.status = "cancelled"
    task.error = null
    cancelled += 1
  }
  paused = false
  await saveQueue(currentProjectPath)
  console.log(`[Ingest Queue] Cancelled all and retained: ${cancelled} tasks`)
  if (!hadProcessingTask) processNext(currentProjectId)
  return cancelled
}

/**
 * Pause queue processing. The currently-running task (if any) is aborted
 * and returned to pending; no pending tasks are handed to the LLM until
 * resumeProcessing() is called. Use this to stop token spend without
 * losing the queue or cancelling work.
 *
 * In-memory only: a paused queue auto-resumes on app restart / project
 * switch (pending tasks are picked up by restoreQueue).
 */
export function pauseProcessing(): void {
  clearRetryTimer()
  paused = true
  const processingTasks = queue.filter(
    (task) => task.projectId === currentProjectId && task.status === "processing",
  )
  if (processingTasks.length > 0) {
    for (const task of processingTasks) {
      task.status = "pending"
      activeRuns.get(task.id)?.controller.abort()
    }
    saveQueue(currentProjectPath).catch((err) => {
      console.warn("[Ingest Queue] Failed to persist paused queue:", err)
    })
  }
  console.log("[Ingest Queue] Paused — in-flight task aborted; no new tasks will start")
}

/**
 * Resume queue processing after pauseProcessing(). Kicks processNext so
 * pending tasks start immediately. A no-op if a task is already running
 * Existing active workers keep their slots until they observe cancellation.
 */
export function resumeProcessing(): void {
  paused = false
  blockedOnLlmConfig = false
  console.log("[Ingest Queue] Resumed")
  if (currentProjectId) processNext(currentProjectId)
}

/** Whether queue processing is currently paused by the user. */
export function isQueuePaused(): boolean {
  return paused
}

/**
 * Get current queue state.
 */
export function getQueue(): readonly IngestTask[] {
  return queue
}

/**
 * Get queue summary.
 */
export function getQueueSummary(): {
  pending: number
  processing: number
  failed: number
  cancelled: number
  completed: number
  total: number
  paused: boolean
  userPaused: boolean
  blockedOnLlmConfig: boolean
} {
  const pending = queue.filter((t) => t.status === "pending").length
  const processingCount = queue.filter((t) => t.status === "processing").length
  const failed = queue.filter((t) => t.status === "failed").length
  const cancelled = queue.filter((t) => t.status === "cancelled").length
  // Done rows stay inside `queue` (session-only), so the array itself is the
  // batch total and `completed` counts its done rows — no separate counter to
  // drift out of sync (the old completedSinceIdle double-counted once done
  // rows started living in the queue).
  const completed = queue.filter((t) => t.status === "done").length
  return {
    pending,
    processing: processingCount,
    failed,
    cancelled,
    completed,
    total: queue.length,
    paused,
    userPaused: paused,
    blockedOnLlmConfig,
  }
}

/**
 * Clear all in-memory queue state without touching disk. Used by tests
 * that want a clean slate between cases. **Production code should use
 * `pauseQueue()` on project switch**, which flushes pending state to
 * disk before clearing memory.
 */
export function clearQueueState(): void {
  queueEpoch += 1
  clearRetryTimer()
  for (const run of activeRuns.values()) {
    run.controller.abort()
    run.releaseCommitTurn()
  }
  if (sweepAbortController) {
    sweepAbortController.abort()
  }
  queue = []
  cancelledInFlightTaskIds.clear()
  activeRuns.clear()
  scheduling = false
  paused = false
  blockedOnLlmConfig = false
  currentProjectId = ""
  currentProjectPath = ""
  sweepAbortController = null
  processedSinceDrain = false
  resetQueueAccounting()
  activeQueueWriteEpoch += 1
  activeQueueWriteRunning = false
  for (const request of pendingActiveQueueWrites.splice(0)) request.resolve()
  commitCoordinator = new IngestCommitCoordinator()
  workerLimit = 1
  notifyQueueListeners()
}

/**
 * Project-switch handshake. Flushes the active project's current queue
 * state to its disk file (so pending/failed tasks survive the switch),
 * reverts any processing task to pending, then clears in-memory state
 * so the next `restoreQueue()` can safely load a different project.
 *
 * Must be called before opening or switching to a different project.
 * Must be `await`ed — the disk flush is async.
 */
export async function pauseQueue(): Promise<void> {
  clearRetryTimer()
  if (!currentProjectId || !currentProjectPath) {
    // Nothing to pause (no active project)
    return
  }

  const pausedProjectPath = currentProjectPath
  queueEpoch += 1

  const runs = [...activeRuns.values()]
  for (const run of runs) {
    run.controller.abort()
    run.releaseCommitTurn()
  }
  if (sweepAbortController) {
    sweepAbortController.abort()
    sweepAbortController = null
  }
  scheduling = false

  // Preparation is safe to abandon after abort, but a commit may already be
  // inside a filesystem operation that cannot observe AbortSignal. Wait only
  // for those active commits before declaring the project switch complete.
  const committingRuns = runs.filter((run) => run.commitActive)
  if (committingRuns.length > 0) {
    await Promise.allSettled(committingRuns.map((run) => run.completion))
  }
  activeRuns.clear()

  // Revert any in-flight processing task back to pending so when the
  // user returns to this project, the task is re-tried from scratch.
  for (const task of queue) {
    if (task.status === "processing") {
      task.status = "pending"
    }
  }

  // Flush the paused state to THIS project's disk before wiping memory.
  await saveQueue(pausedProjectPath)
  // A scheduler that passed its registry guard just before the epoch changed
  // may have persisted one final processing snapshot. Normalize once more
  // after the write queue drains so the durable state is always restartable.
  for (const task of queue) {
    if (task.status === "processing") task.status = "pending"
  }
  await saveQueue(pausedProjectPath)

  queue = []
  cancelledInFlightTaskIds.clear()
  blockedOnLlmConfig = false
  currentProjectId = ""
  currentProjectPath = ""
  processedSinceDrain = false
  resetQueueAccounting()
  notifyQueueListeners()
}

// ── Restore on startup ───────────────────────────────────────────────────

/**
 * Load queue from disk. Called on app startup and when opening / switching
 * to a project. Restored pending tasks resume automatically; otherwise a
 * process restart can leave durable work stalled with no visible failure.
 * `pauseQueue()` must have been called first (or the active project already
 * cleared) so that in-memory state is not contaminated from the previous
 * project.
 */
export async function restoreQueue(
  projectId: string,
  projectPath: string,
): Promise<void> {
  queueEpoch += 1
  const pp = normalizePath(projectPath)
  // Defensive: reset in-memory state (should already be empty via
  // pauseQueue, but clearing again costs nothing).
  queue = []
  cancelledInFlightTaskIds.clear()
  activeRuns.clear()
  scheduling = false
  clearRetryTimer()
  // Every project loads un-paused. Pause is a current-session control;
  // it does not carry across project switches or app restarts.
  paused = false
  blockedOnLlmConfig = false
  resetQueueAccounting()
  currentProjectId = projectId
  currentProjectPath = pp

  await inactiveQueueWrite

  const saved = await loadQueue(pp, projectId)

  if (saved.length === 0) {
    notifyQueueListeners()
    return
  }

  // Drop any cross-project contamination (shouldn't happen in practice
  // but defends against a corrupt queue file).
  const mine = saved.filter((t) => t.projectId === projectId)
  if (mine.length !== saved.length) {
    console.warn(
      `[Ingest Queue] Dropped ${saved.length - mine.length} cross-project tasks during restore`,
    )
  }

  // Reset any "processing" tasks back to "pending" (interrupted by app close)
  let restored = 0
  for (const task of mine) {
    if (task.status === "processing") {
      task.status = "pending"
      restored++
    }
  }

  queue = mine
  await saveQueue(pp)

  const pending = queue.filter((t) => t.status === "pending").length
  const failed = queue.filter((t) => t.status === "failed").length

  if (pending > 0 || restored > 0) {
    if (!hasUsableLlm(getTaskLlmConfig("ingest"))) {
      blockedOnLlmConfig = true
      for (const task of queue) {
        if (task.status === "pending" && !task.error) {
          task.error = "LLM not configured — set an ingest model in Settings, then resume"
        }
      }
      await saveQueue(pp)
      console.warn(
        `[Ingest Queue] Restored ${pending} pending task(s), but ingest LLM is not configured; leaving them pending`,
      )
      return
    }
    console.log(`[Ingest Queue] Restored: ${pending} pending resumed automatically, ${failed} failed, ${restored} reset from interrupted`)
    processNext(projectId)
  }
}

// ── Processing ────────────────────────────────────────────────────────────

/** Retries allowed on top of the initial attempt (so up to 4 attempts total).
 *  Exported for UI labels ("n/3") so there is a single source of truth. */
export const MAX_RETRIES = 3
/** First retry waits ~3s, then 6s, then 12s (nominal, before jitter). */
const RETRY_BASE_DELAY_MS = 3_000
const RETRY_BACKOFF_FACTOR = 2
/** ±50% jitter so a batch that failed together does not retry in lockstep. */
const RETRY_JITTER_RATIO = 0.5

/**
 * Exponential backoff with jitter for retry number `retryAttempt` (1-based).
 * Nominal sequence 3s → 6s → 12s; jitter widens it to 1.5–4.5s / 3–9s / 6–18s.
 */
export function backoffDelayMs(
  retryAttempt: number,
  random: () => number = Math.random,
): number {
  const base = RETRY_BASE_DELAY_MS * RETRY_BACKOFF_FACTOR ** (retryAttempt - 1)
  const jitter = base * RETRY_JITTER_RATIO
  return base + (random() * 2 - 1) * jitter
}

/** True when a pending task is allowed to be handed to a worker now. */
function isSchedulable(task: IngestTask, now: number = Date.now()): boolean {
  return !task.retryAt || task.retryAt <= now
}

/** True while a pending task of this project is waiting out a retry backoff
 *  (retryAt in the future and its run already exited). While this holds, the
 *  scheduler must NOT hand later tasks to workers: the retrying task owns the
 *  next slot, and the queue only moves on once its retries are exhausted
 *  (retry-first semantics — up to MAX_RETRIES retries before the next task
 *  starts). */
function hasBackoffWaiter(projectId: string, now: number = Date.now()): boolean {
  return queue.some((task) =>
    task.projectId === projectId &&
    task.status === "pending" &&
    !activeRuns.has(task.id) &&
    task.retryAt !== undefined &&
    task.retryAt > now,
  )
}

/** Single module-level timer that wakes `processNext` for the earliest
 *  backoff-expiring task. `queueEpoch` guards against a switch project. */
let retryTimer: ReturnType<typeof setTimeout> | null = null

function clearRetryTimer(): void {
  if (retryTimer) {
    clearTimeout(retryTimer)
    retryTimer = null
  }
}

/** (Re)arm the retry timer for the soonest `retryAt` in this project's queue.
 *  Idempotent: calling it repeatedly replaces the pending timer instead of
 *  stacking callbacks, so the multi-worker / finally paths stay safe. Armed
 *  even when other runnable tasks exist: under retry-first scheduling those
 *  tasks are HELD until the backoff expires, so this timer is the only thing
 *  that will wake the scheduler. */
function scheduleRetryTimer(projectId: string): void {
  clearRetryTimer()
  const now = Date.now()
  let earliest = Number.POSITIVE_INFINITY
  for (const task of queue) {
    if (task.projectId !== projectId || task.status !== "pending") continue
    if (activeRuns.has(task.id)) continue
    if (task.retryAt === undefined) continue
    if (task.retryAt < earliest) earliest = task.retryAt
  }
  if (!Number.isFinite(earliest)) return
  const epoch = queueEpoch
  retryTimer = setTimeout(() => {
    retryTimer = null
    if (currentProjectId !== projectId || queueEpoch !== epoch) return
    if (paused) return
    void processNext(projectId)
  }, Math.max(0, earliest - now))
}

async function onQueueDrained(projectId: string, projectPath: string, epoch: number): Promise<void> {
  if (!processedSinceDrain) return
  // Stale-context guard — if we switched projects mid-drain, the sweep
  // would burn tokens analyzing the wrong project.
  if (currentProjectId !== projectId || queueEpoch !== epoch) return
  processedSinceDrain = false

  sweepAbortController = new AbortController()
  const signal = sweepAbortController.signal

  try {
    const { sweepResolvedReviews } = await import("@/lib/sweep-reviews")
    if (currentProjectId !== projectId || queueEpoch !== epoch) return
    await sweepResolvedReviews(projectPath, signal)
  } catch (err) {
    console.error("[Ingest Queue] Failed to load sweep-reviews:", err)
  } finally {
    if (sweepAbortController && sweepAbortController.signal === signal) {
      sweepAbortController = null
    }
  }
}

async function runTask(
  projectId: string,
  projectPath: string,
  task: IngestTask,
  run: ActiveIngestRun,
  runCommit: ReturnType<IngestCommitCoordinator["reserve"]>["runCommit"],
): Promise<void> {
  const fullSourcePath = isAbsolutePath(task.sourcePath)
    ? normalizePath(task.sourcePath)
    : `${projectPath}/${task.sourcePath}`
  const trackWrittenFile = (relativePath: string): void => {
    if (!run.writtenFiles.includes(relativePath)) run.writtenFiles.push(relativePath)
  }
  /** Failure text handed to the trace so a failed step shows why. */
  let traceError: string | undefined

  try {
    const writtenFiles = await autoIngest(
      projectPath,
      fullSourcePath,
      getTaskLlmConfig("ingest"),
      run.controller.signal,
      task.folderContext,
      trackWrittenFile,
      { runCommit, traceTaskId: task.id },
    )
    if (currentProjectId !== projectId || run.epoch !== queueEpoch) return
    run.writtenFiles = writtenFiles

    const currentTask = queue.find((candidate) => candidate.id === task.id)
    if (cancelledInFlightTaskIds.delete(task.id) || currentTask?.status === "cancelled") {
      // Written paths may be pre-existing pages that were merged in place.
      // Without a reliable old-content snapshot, deleting them would be data
      // loss. Keep completed atomic writes and let a retry converge via merge.
      traceError = "Ingest cancelled"
      await saveQueue(projectPath)
      return
    }
    if (writtenFiles.length === 0) throw new Error("Ingest produced no output files")

    cancelledInFlightTaskIds.delete(task.id)
    // Mark the task done IN PLACE so the dock keeps rendering the row at its
    // enqueue position (green check + "done" tag + hover details). Done rows
    // are filtered from `saveQueue`, so they never round-trip through disk —
    // the documented session-only contract.
    task.status = "done"
    task.error = null
    task.retryAt = undefined
    task.writtenFiles = [...writtenFiles]
    task.completedAt = Date.now()
    processedSinceDrain = true
    await saveQueue(projectPath)
    console.log(`[Ingest Queue] Done: ${task.sourcePath}`)
  } catch (err) {
    if (currentProjectId !== projectId || run.epoch !== queueEpoch) return
    const currentTask = queue.find((candidate) => candidate.id === task.id)
    if (cancelledInFlightTaskIds.delete(task.id) || currentTask?.status === "cancelled") {
      traceError = "Ingest cancelled"
      await saveQueue(projectPath)
      return
    }
    if (currentTask?.status === "pending") {
      await saveQueue(projectPath)
      return
    }

    const message = err instanceof Error ? err.message : String(err)
    traceError = message
    if (
      err instanceof Error
      && "nonRetryable" in err
      && (err as Error & { nonRetryable?: unknown }).nonRetryable === true
    ) {
      task.status = "failed"
      task.error = message
      await saveQueue(projectPath)
      console.log(`[Ingest Queue] Failed without retry: ${task.sourcePath} — ${message}`)
      return
    }
    task.error = message
    if (task.retryCount >= MAX_RETRIES) {
      task.status = "failed"
      task.retryAt = undefined
      console.log(`[Ingest Queue] Failed after ${MAX_RETRIES} retries: ${task.sourcePath} — ${message}`)
    } else {
      // Per-task exponential backoff instead of an immediate requeue: the
      // scheduler only picks this task up once `retryAt` has passed, and the
      // other queued tasks keep going meanwhile (no queue-wide pause, even
      // for 429s — a burned quota must not stall unrelated work).
      task.retryCount += 1
      task.status = "pending"
      task.retryAt = Date.now() + backoffDelayMs(task.retryCount)
      console.log(
        `[Ingest Queue] Error (retry ${task.retryCount}/${MAX_RETRIES} in ${Math.max(0, Math.round((task.retryAt - Date.now()) / 1000))}s): ${task.sourcePath} — ${message}`,
      )
    }
    await saveQueue(projectPath)
  } finally {
    // Close the live trace on every exit path (done / failed / cancelled /
    // project switch). Steps the pipeline never reached stay `pending`.
    useTaskTraceStore.getState().finishTrace(task.id, traceError)
    run.releaseCommitTurn()
    if (activeRuns.get(task.id) === run) activeRuns.delete(task.id)
    if (currentProjectId === projectId && run.epoch === queueEpoch && !paused) processNext(projectId)
  }
}

async function startTask(projectId: string, task: IngestTask): Promise<boolean> {
  const startEpoch = queueEpoch
  const registryPath = await getProjectPathById(projectId)
  const projectPath = registryPath ? normalizePath(registryPath) : ""
  if (currentProjectId !== projectId || queueEpoch !== startEpoch) return false
  if (!projectPath) {
    task.status = "failed"
    task.error = "Project not found in registry (was it deleted?)"
    await saveQueue(currentProjectPath)
    return true
  }

  const llmConfig = getTaskLlmConfig("ingest")
  if (!hasUsableLlm(llmConfig)) {
    blockedOnLlmConfig = true
    task.status = "pending"
    task.error ||= "LLM not configured — set an ingest model in Settings, then resume"
    await saveQueue(projectPath)
    return false
  }
  task.error = null

  const reservation = commitCoordinator.reserve()
  const run: ActiveIngestRun = {
    taskId: task.id,
    epoch: startEpoch,
    controller: new AbortController(),
    writtenFiles: [],
    releaseCommitTurn: reservation.release,
    commitActive: false,
    completion: Promise.resolve(),
  }
  task.status = "processing"
  task.retryAt = undefined
  activeRuns.set(task.id, run)
  await saveQueue(projectPath)
  if (currentProjectId !== projectId || run.epoch !== queueEpoch) {
    run.controller.abort()
    reservation.release()
    activeRuns.delete(task.id)
    return false
  }

  console.log(`[Ingest Queue] Processing: ${task.sourcePath} (${queue.filter((candidate) => candidate.projectId === projectId && candidate.status === "pending").length} remaining)`)
  const orderedCommit: typeof reservation.runCommit = (operation) =>
    reservation.runCommit(async () => {
      run.commitActive = true
      try {
        return await operation()
      } finally {
        run.commitActive = false
      }
    })
  run.completion = runTask(projectId, projectPath, task, run, orderedCommit)
  return true
}

async function processNext(projectId: string): Promise<void> {
  if (scheduling || currentProjectId !== projectId) return
  if (paused) return
  if (blockedOnLlmConfig) {
    if (!hasUsableLlm(getTaskLlmConfig("ingest"))) return
    blockedOnLlmConfig = false
  }
  const epoch = queueEpoch
  scheduling = true
  try {
    while (activeRuns.size < workerLimit && currentProjectId === projectId && !paused && !blockedOnLlmConfig) {
      // Retry-first scheduling: a task sitting out its retry backoff owns the
      // next worker slot — later tasks must not jump ahead of its retry. The
      // retry timer wakes this loop once the backoff expires.
      if (hasBackoffWaiter(projectId)) break
      // `retryAt` in the future means this task is sitting out a backoff
      // window; skip it instead of burning a worker slot on it.
      const next = queue.find((task) =>
        task.projectId === projectId &&
        task.status === "pending" &&
        !activeRuns.has(task.id) &&
        isSchedulable(task)
      )
      if (!next) break
      if (!(await startTask(projectId, next))) break
    }

    const hasRunnablePending = queue.some((task) =>
      task.projectId === projectId &&
      task.status === "pending" &&
      !activeRuns.has(task.id) &&
      isSchedulable(task)
    )
    if (activeRuns.size === 0 && !hasRunnablePending) {
      // A pending task still waiting out its backoff must not trigger the
      // drain sweep — the batch is not finished, it is retrying.
      const hasWaitingRetry = queue.some((task) =>
        task.projectId === projectId &&
        task.status === "pending" &&
        !activeRuns.has(task.id)
      )
      if (!hasWaitingRetry) {
        const pathAtDrain = currentProjectPath
        onQueueDrained(projectId, pathAtDrain, epoch).catch((err) =>
          console.error("[Ingest Queue] sweep failed:", err)
        )
      }
    }
  } finally {
    scheduling = false
    const hasRunnable = queue.some((task) =>
      task.projectId === projectId &&
      task.status === "pending" &&
      !activeRuns.has(task.id) &&
      isSchedulable(task)
    )
    const hasAnyPending = queue.some((task) =>
      task.projectId === projectId && task.status === "pending"
    )
    const needsDrain = processedSinceDrain && activeRuns.size === 0 && !hasAnyPending
    const hasWorkerCapacity = activeRuns.size < workerLimit
    // While a retry backoff holds the queue, runnable tasks must NOT be
    // re-kicked (that would spin this microtask loop forever) — arm the
    // retry timer instead; it wakes processNext when the backoff expires.
    const retryHold = hasBackoffWaiter(projectId)
    if (currentProjectId === projectId && !paused && !blockedOnLlmConfig && ((hasWorkerCapacity && hasRunnable && !retryHold) || needsDrain)) {
      queueMicrotask(() => void processNext(projectId))
    } else if (currentProjectId === projectId && !paused && hasAnyPending) {
      // Everything left is waiting on a backoff window: wake up once the
      // earliest one expires (single idempotent timer per module).
      scheduleRetryTimer(projectId)
    }
  }
}
